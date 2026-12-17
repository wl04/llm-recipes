import errno
import os
import stat
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.rename import exclusive_between
from llm_recipes.infrastructure.storage import import_transfer
from llm_recipes.infrastructure.storage.import_transfer import stamp, transfer

_MODES = ("move", "copy", "symlink", "hard-link")


def test_stamp_reports_file_identity_for_canonical_source(tmp_path: Path) -> None:
    source = tmp_path / "model.gguf"
    source.write_bytes(b"GGUF")
    info = source.stat()

    assert stamp(source) == (info.st_dev, info.st_ino, 4, info.st_mtime_ns, info.st_ctime_ns)


@pytest.mark.parametrize("alias", ["file", "directory"])
def test_stamp_rejects_noncanonical_source_when_path_contains_symlink(
    tmp_path: Path, alias: str
) -> None:
    source = tmp_path / "model.gguf"
    source.touch()
    link = tmp_path / "link"
    link.symlink_to(source if alias == "file" else tmp_path)

    with pytest.raises(Problem) as caught:
        stamp(link if alias == "file" else link / source.name)

    assert caught.value.reason == Reason.CHANGED


def test_stamp_rejects_nonregular_source_when_entry_is_fifo(tmp_path: Path) -> None:
    source = tmp_path / "model.gguf"
    os.mkfifo(source)

    with pytest.raises(Problem) as caught:
        stamp(source)

    assert caught.value.reason == Reason.CHANGED


def test_stamp_rejects_managed_source_when_blob_marker_present(tmp_path: Path) -> None:
    source = tmp_path / "model.gguf"
    source.touch()
    os.setxattr(source, "user.llm-recipes.stage", b"managed")

    with pytest.raises(Problem) as caught:
        stamp(source)

    assert caught.value.reason == Reason.BLOCKED


@pytest.mark.parametrize("mode", _MODES)
def test_transfer_publishes_expected_entry_after_recording_stage(tmp_path: Path, mode: str) -> None:
    source = tmp_path / "model.gguf"
    source.write_bytes(b"GGUF")
    directory = tmp_path / "import"
    directory.mkdir()
    destination = directory / source.name
    expected = stamp(source)
    recorded: list[tuple[int, int, int, int, int]] = []
    copied: list[int] = []

    def stage(evidence: tuple[int, int, int, int, int]) -> None:
        assert not destination.exists()
        assert stamp(source) == expected
        if mode == "copy":
            assert list(directory.iterdir()) == []
            assert evidence[2] == 4
        recorded.append(evidence)

    receipts: list[tuple[int, int, int, int, int]] = []

    def published(identity: tuple[int, int, int, int, int]) -> None:
        assert destination.read_bytes() == b"GGUF"
        receipts.append(identity)

    receipt = transfer(
        source,
        destination,
        expected,
        mode,
        cancelled=lambda: False,
        progress=copied.append,
        stage=stage,
        published=published,
    )

    assert receipts == [receipt]
    assert receipt == stamp(source if mode == "symlink" else destination)
    assert destination.read_bytes() == b"GGUF"
    assert tuple(directory.iterdir()) == (destination,)
    assert source.exists() == (mode != "move")
    if mode == "copy":
        assert copied == [4]
        assert len(recorded) == 1
        assert recorded[0][:4] == stamp(destination)[:4]
        assert recorded[0][:2] != expected[:2]
    else:
        assert copied == []
        assert recorded == [expected]
        if mode == "symlink":
            assert destination.readlink() == source
        else:
            assert not destination.is_symlink()
            assert stamp(destination)[:2] == expected[:2]


@pytest.mark.parametrize("mode", _MODES)
def test_transfer_leaves_existing_entry_untouched_when_destination_collides(
    tmp_path: Path, mode: str
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"
    destination.symlink_to(tmp_path / "missing")
    recorded: list[tuple[int, int, int, int, int]] = []

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            mode,
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=recorded.append,
        )

    assert caught.value.reason == Reason.CONFLICT
    assert destination.readlink() == tmp_path / "missing"
    assert source.read_bytes() == b"GGUF"
    assert recorded == []


@pytest.mark.parametrize("mode", _MODES)
def test_transfer_leaves_destination_untouched_when_source_changes(
    tmp_path: Path, mode: str
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"
    expected = stamp(source)
    source.write_bytes(b"different")
    recorded: list[tuple[int, int, int, int, int]] = []

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            expected,
            mode,
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=recorded.append,
        )

    assert caught.value.reason == Reason.CHANGED
    assert not destination.exists()
    assert source.read_bytes() == b"different"
    assert recorded == []


@pytest.mark.parametrize("mode", _MODES)
def test_transfer_preserves_collision_when_entry_appears_during_stage(
    tmp_path: Path, mode: str
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"

    def stage(_: tuple[int, int, int, int, int]) -> None:
        destination.write_bytes(b"occupied")

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            mode,
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=stage,
        )

    assert caught.value.reason == Reason.CONFLICT
    assert destination.read_bytes() == b"occupied"
    assert source.read_bytes() == b"GGUF"
    assert set(tmp_path.iterdir()) == {source, destination}


def test_transfer_refuses_publication_when_destination_parent_is_replaced(tmp_path: Path) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    directory = tmp_path / "import"
    directory.mkdir()
    destination = directory / "model.gguf"
    displaced = tmp_path / "displaced"

    def stage(_: tuple[int, int, int, int, int]) -> None:
        directory.rename(displaced)
        directory.mkdir()

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            "copy",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=stage,
        )

    assert caught.value.reason == Reason.CHANGED
    assert not tuple(directory.iterdir())
    assert not tuple(displaced.iterdir())


def test_transfer_removes_only_own_partial_when_copy_is_cancelled(tmp_path: Path) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"
    copied: list[int] = []
    recorded: list[tuple[int, int, int, int, int]] = []

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            "copy",
            cancelled=lambda: bool(copied),
            progress=copied.append,
            stage=recorded.append,
        )

    assert caught.value.reason == Reason.BLOCKED
    assert copied == [4]
    assert recorded == []
    assert tuple(tmp_path.iterdir()) == (source,)


@pytest.mark.parametrize("mode", _MODES)
def test_transfer_preserves_output_when_publication_durability_is_uncertain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"
    fsync = os.fsync

    def fail_directory_sync(fd: int) -> None:
        if stat.S_ISDIR(os.fstat(fd).st_mode) and os.path.lexists(destination):
            raise OSError(errno.EIO, "Directory sync failed")
        fsync(fd)

    monkeypatch.setattr(os, "fsync", fail_directory_sync)
    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            mode,
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
        )

    assert caught.value.reason == Reason.UNCERTAIN
    assert destination.read_bytes() == b"GGUF"
    assert source.exists() == (mode != "move")


@pytest.mark.parametrize("existing_parent", [False, True])
def test_transfer_refuses_destination_parent_when_missing_or_aliased(
    tmp_path: Path,
    existing_parent: bool,
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    directory = tmp_path / "import"
    if existing_parent:
        directory.symlink_to(tmp_path)
    staged: list[tuple[int, int, int, int, int]] = []

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            directory / "model.gguf",
            stamp(source),
            "move",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=staged.append,
        )

    assert caught.value.reason == (Reason.CHANGED if existing_parent else Reason.MISSING)
    assert staged == []
    assert source.read_bytes() == b"GGUF"
    assert not (tmp_path / "model.gguf").exists()
    assert directory.is_symlink() == existing_parent


@pytest.mark.parametrize("mode", ["move", "hard-link"])
def test_transfer_does_not_fallback_when_filesystem_rejects_cross_mount_operation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"

    def cross_mount(*_args: object, **_kwargs: object) -> None:
        raise OSError(errno.EXDEV, "Cross-mount operation")

    if mode == "move":
        monkeypatch.setattr(
            "llm_recipes.infrastructure.storage.import_transfer.exclusive_between",
            cross_mount,
        )
    else:
        monkeypatch.setattr(os, "link", cross_mount)

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            mode,
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
        )

    assert caught.value.reason == Reason.UNSUPPORTED
    assert tuple(tmp_path.iterdir()) == (source,)
    assert source.read_bytes() == b"GGUF"


def test_transfer_preserves_unknown_staging_entry_when_stage_name_is_occupied(
    tmp_path: Path,
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    directory = tmp_path / "import"
    directory.mkdir()
    destination = directory / "model.gguf"
    partial = import_transfer.staging_path(destination, "copy")

    def stage(_: tuple[int, int, int, int, int]) -> None:
        partial.write_bytes(b"not ours")

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            "copy",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=stage,
        )

    assert caught.value.reason == Reason.UNCERTAIN
    assert not destination.exists()
    assert tuple(directory.iterdir()) == (partial,)
    assert partial.read_bytes() == b"not ours"


@pytest.mark.parametrize("occupied", [False, True])
def test_transfer_keeps_replacement_out_of_destination_when_move_capture_races(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, occupied: bool
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    original = tmp_path / "original.gguf"
    directory = tmp_path / "import"
    directory.mkdir()
    destination = directory / "model.gguf"

    def replace_at_capture(origin: int, name: str, target: int, final: str) -> None:
        if name == source.name:
            source.rename(original)
            source.write_bytes(b"not the approved inode")
            exclusive_between(origin, name, target, final)
            if occupied:
                source.write_bytes(b"new source")
        else:
            exclusive_between(origin, name, target, final)

    monkeypatch.setattr(import_transfer, "exclusive_between", replace_at_capture)
    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            "move",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
        )

    assert not destination.exists()
    assert original.read_bytes() == b"GGUF"
    if occupied:
        (retained,) = directory.iterdir()
        assert retained.read_bytes() == b"not the approved inode"
        assert retained == import_transfer.staging_path(destination, "move")
        assert caught.value.reason == Reason.UNCERTAIN
        assert caught.value.resource == str(retained)
        assert "source name is occupied" in caught.value.detail
        assert source.read_bytes() == b"new source"
    else:
        assert caught.value.reason == Reason.CHANGED
        assert list(directory.iterdir()) == []
        assert source.read_bytes() == b"not the approved inode"


def test_transfer_restores_captured_source_when_final_move_name_collides(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    directory = tmp_path / "import"
    directory.mkdir()
    destination = directory / "model.gguf"
    expected = stamp(source)

    def collide_on_publication(origin: int, name: str, target: int, final: str) -> None:
        if final == destination.name:
            assert not source.exists()
            destination.write_bytes(b"occupied")
        exclusive_between(origin, name, target, final)

    monkeypatch.setattr(import_transfer, "exclusive_between", collide_on_publication)
    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            expected,
            "move",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
        )

    assert caught.value.reason == Reason.CONFLICT
    assert stamp(source)[:4] == expected[:4]
    assert destination.read_bytes() == b"occupied"
    assert list(directory.iterdir()) == [destination]


def test_transfer_links_only_open_inode_when_source_name_changes_at_link_boundary(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    original = tmp_path / "original.gguf"
    destination = tmp_path / "model.gguf"
    expected = stamp(source)
    link = os.link

    def replace_at_link(
        origin: str, target: str, *, dst_dir_fd: int | None = None, follow_symlinks: bool = True
    ) -> None:
        source.rename(original)
        source.write_bytes(b"not the approved inode")
        link(origin, target, dst_dir_fd=dst_dir_fd, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(os, "link", replace_at_link)
    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            expected,
            "hard-link",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
        )

    assert caught.value.reason == Reason.UNCERTAIN
    assert stamp(destination) == stamp(original)
    assert stamp(destination)[:4] == expected[:4]
    assert source.read_bytes() == b"not the approved inode"


def test_transfer_preserves_existing_quarantine_when_move_capture_collides(tmp_path: Path) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"
    quarantine = import_transfer.staging_path(destination, "move")
    quarantine.write_bytes(b"prior capture")
    expected = stamp(source)

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            expected,
            "move",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
        )

    assert caught.value.reason == Reason.CONFLICT
    assert stamp(source) == expected
    assert not destination.exists()
    assert quarantine.read_bytes() == b"prior capture"


def test_transfer_preserves_verified_output_when_receipt_callback_fails(tmp_path: Path) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"

    def fail_receipt(identity: tuple[int, int, int, int, int]) -> None:
        assert identity == stamp(destination)
        raise OSError(errno.EIO, "Receipt unavailable")

    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            stamp(source),
            "copy",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
            published=fail_receipt,
        )

    assert caught.value.reason == Reason.UNCERTAIN
    assert destination.read_bytes() == b"GGUF"
    assert set(tmp_path.iterdir()) == {source, destination}


def test_transfer_retains_quarantine_when_move_capture_cannot_be_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = tmp_path / "source.gguf"
    source.write_bytes(b"GGUF")
    destination = tmp_path / "model.gguf"
    quarantine = import_transfer.staging_path(destination, "move")
    expected = stamp(source)
    receipts: list[tuple[int, int, int, int, int]] = []

    def fail_sync(_fd: int) -> None:
        raise OSError(errno.EIO, "Directory sync failed")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(Problem) as caught:
        transfer(
            source,
            destination,
            expected,
            "move",
            cancelled=lambda: False,
            progress=lambda _: None,
            stage=lambda _: None,
            published=receipts.append,
        )

    assert caught.value.reason == Reason.UNCERTAIN
    assert caught.value.resource == str(quarantine)
    assert not source.exists()
    assert not destination.exists()
    assert stamp(quarantine)[:4] == expected[:4]
    assert receipts == []

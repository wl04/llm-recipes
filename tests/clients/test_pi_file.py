import os
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event

import pytest

from llm_recipes.application.clients.pi import Entry
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.clients.pi import PiFile

KEY = "llm-recipes-8000"
ENTRY = Entry(8000, "local", 4096, None, False)


@pytest.mark.parametrize(
    "raw",
    [
        b"",
        b"[]",
        b'{"canary": 0}',
        b'{"providers": {"other": {"apiKey": "canary", "apiKey": "second"}}}',
        b'{"providers": {}, "providers": {}}',
        b'{"providers": []}',
        b'{"providers": {"other": null}}',
        b'{"providers": {}, "value": NaN}',
        b'{"providers": {}, "value": 1e999}',
        b'{"providers": "canary"',
        b"\xff",
        b"{}" + b" " * (1 << 20),
    ],
    ids=[
        "empty",
        "array",
        "foreign",
        "nested-duplicate",
        "duplicate",
        "providers-array",
        "null-provider",
        "nan",
        "overflow",
        "malformed",
        "non-utf8",
        "oversized",
    ],
)
def test_preview_refuses_unsafe_document_without_disclosing_contents(
    tmp_path: Path, raw: bytes
) -> None:
    path = tmp_path / "models.json"
    path.touch(mode=0o600)
    path.write_bytes(raw)
    client = PiFile(path)
    observed: list[str] = []

    with pytest.raises(Problem) as error:
        client.preview(KEY, "", ENTRY)
    with pytest.raises(Problem):
        client.reconcile(KEY, observed.append)

    assert "canary" not in repr(error.value)
    assert not observed
    assert path.read_bytes() == raw
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("kind", ["symlink", "hardlink", "fifo", "writable", "directory"])
def test_preview_refuses_unsafe_file_before_reading(tmp_path: Path, kind: str) -> None:
    path = tmp_path / "models.json"
    other = tmp_path / "other"
    other.touch(mode=0o600)
    other.write_text("{}")
    if kind == "symlink":
        path.symlink_to(other)
    elif kind == "hardlink":
        path.hardlink_to(other)
    elif kind == "fifo":
        os.mkfifo(path, mode=0o600)
    elif kind == "writable":
        path.write_text("{}")
        path.chmod(0o620)
    else:
        path.mkdir()

    with pytest.raises(Problem):
        PiFile(path).preview(KEY, "", ENTRY)

    assert other.read_text() == "{}"


def test_preview_refuses_untrusted_paths_without_creating_missing_directories(
    tmp_path: Path,
) -> None:
    link = tmp_path / "link"
    link.symlink_to(tmp_path)
    shared = tmp_path / "shared"
    shared.mkdir()
    shared.chmod(0o755)
    private = tmp_path / "private"
    private.mkdir(mode=0o700)

    for path in (
        tmp_path / "foreign.json",
        link / "models.json",
        link / "private" / "models.json",
        private / ".." / "models.json",
        shared / "models.json",
        tmp_path / "missing" / "models.json",
    ):
        with pytest.raises(Problem):
            PiFile(path).preview(KEY, "", ENTRY)

    assert not (tmp_path / "missing").exists()


def test_apply_writes_nothing_when_reservation_is_cancelled(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    path.touch(mode=0o600)
    path.write_text("{}")
    client = PiFile(path)
    change = client.preview(KEY, "", ENTRY)
    observed: list[str] = []

    def cancel() -> None:
        raise Problem(Reason.BLOCKED, "Cancelled")

    with pytest.raises(Problem) as error:
        client.apply(change, ENTRY, cancel, observed.append)

    assert error.value.reason == Reason.BLOCKED
    assert path.read_text() == "{}"
    assert list(tmp_path.iterdir()) == [path]
    assert not observed


@pytest.mark.parametrize("pause_at", ["reserve", "confirm"])
def test_apply_excludes_concurrent_writers_and_reconciliation_across_publication(
    tmp_path: Path, pause_at: str
) -> None:
    path = tmp_path / "models.json"
    writer = PiFile(path)
    competitor = PiFile(path)
    change = writer.preview(KEY, "", ENTRY)
    paused = Event()
    resume = Event()
    observed: list[str] = []

    def pause(stage: str) -> None:
        if stage == pause_at:
            paused.set()
            assert resume.wait(5)

    def confirm(fingerprint: str) -> None:
        pause("confirm")
        observed.append(fingerprint)

    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(writer.apply, change, ENTRY, lambda: pause("reserve"), confirm)
        try:
            assert paused.wait(5)
            with pytest.raises(Problem) as busy:
                competitor.apply(
                    change, ENTRY, lambda: observed.append("reserved"), observed.append
                )
            with pytest.raises(Problem) as locked:
                competitor.reconcile(KEY, observed.append)
            assert busy.value.reason == locked.value.reason == Reason.BLOCKED
        finally:
            resume.set()
        future.result(timeout=5)

    assert observed == [ENTRY.fingerprint]


def test_apply_preserves_external_edit_when_file_changes_during_reservation(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    client = PiFile(path)
    change = client.preview(KEY, "", ENTRY)
    confirmed: list[str] = []

    def edit() -> None:
        path.touch(mode=0o600)
        path.write_text('{"providers":{"external":{}}}')

    with pytest.raises(Problem) as error:
        client.apply(change, ENTRY, edit, confirmed.append)

    assert error.value.reason == Reason.UNCERTAIN
    assert not confirmed
    assert path.read_text() == '{"providers":{"external":{}}}'
    assert list(tmp_path.iterdir()) == [path]


def test_apply_refuses_backup_when_directory_is_replaced_during_reservation(tmp_path: Path) -> None:
    directory = tmp_path / "private"
    moved = tmp_path / "moved"
    directory.mkdir(mode=0o700)
    path = directory / "models.json"
    path.touch(mode=0o600)
    path.write_text("{}")
    client = PiFile(path)
    change = client.preview(KEY, "", ENTRY)
    confirmed: list[str] = []

    def replace_directory() -> None:
        directory.rename(moved)
        directory.mkdir(mode=0o700)

    with pytest.raises(Problem) as error:
        client.apply(change, ENTRY, replace_directory, confirmed.append)

    assert error.value.reason == Reason.UNCERTAIN
    assert not confirmed
    assert not list(directory.iterdir())
    assert list(moved.iterdir()) == [moved / "models.json"]


def test_apply_keeps_original_when_backup_cannot_be_synced(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "models.json"
    path.touch(mode=0o600)
    path.write_text("{}")
    client = PiFile(path)
    change = client.preview(KEY, "", ENTRY)
    observed: list[str] = []

    def fail_sync(_fd: int) -> None:
        raise OSError("canary")

    monkeypatch.setattr(os, "fsync", fail_sync)
    with pytest.raises(Problem) as error:
        client.apply(change, ENTRY, lambda: observed.append("reserved"), observed.append)

    assert error.value.reason == Reason.UNCERTAIN
    assert "canary" not in repr(error.value)
    assert observed == ["reserved"]
    assert path.read_text() == "{}"
    assert list(tmp_path.iterdir()) == [path]


def test_reconcile_observes_interrupted_publication_and_absence_without_writes(
    tmp_path: Path,
) -> None:
    path = tmp_path / "models.json"
    client = PiFile(path)
    change = client.preview(KEY, "", ENTRY)
    observed: list[str] = []

    def fail_confirm(_fingerprint: str) -> None:
        raise RuntimeError("canary")

    client.reconcile(KEY, observed.append)
    assert not list(tmp_path.iterdir())
    with pytest.raises(Problem) as error:
        client.apply(change, ENTRY, lambda: None, fail_confirm)
    initial = path.stat()
    PiFile(path).reconcile(KEY, observed.append)

    assert error.value.reason == Reason.UNCERTAIN
    assert "canary" not in repr(error.value)
    assert observed == ["", ENTRY.fingerprint]
    assert path.stat() == initial
    assert list(tmp_path.iterdir()) == [path]

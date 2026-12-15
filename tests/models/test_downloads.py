import hashlib
import io
import os
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from threading import Event

import pytest

from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.downloads import Response
from llm_recipes.infrastructure.storage.blobs import Blobs

PAYLOAD = b"tiny artificial data"
SHA = hashlib.sha256(PAYLOAD).hexdigest()
URL = "https://example.invalid/revision/pinned.bin"
FILE = PinnedFile("weights.gguf", URL, len(PAYLOAD), SHA)


class Transfer:
    def __init__(self) -> None:
        self.body = PAYLOAD
        self.offsets: list[int] = []
        self.status: int | None = None
        self.content_range: str | None = None

    @contextmanager
    def __call__(self, file: PinnedFile, offset: int) -> Iterator[Response]:
        self.offsets.append(offset)
        span = f"bytes {offset}-{file.size - 1}/{file.size}" if offset else ""
        yield Response(
            self.status or (206 if offset else 200),
            self.content_range or span,
            file.size - offset,
            io.BytesIO(self.body[offset:]),
        )


@pytest.fixture
def transfer() -> Transfer:
    return Transfer()


@pytest.fixture
def blobs(tmp_path: Path, transfer: Transfer) -> Blobs:
    return Blobs(tmp_path, lambda: "store", "store", transfer)


def test_acquire_resumes_from_verified_range_then_reuses_offline(
    blobs: Blobs, transfer: Transfer
) -> None:
    transfer.body = PAYLOAD[:5]
    with pytest.raises(Problem):
        blobs.acquire(FILE)
    assert not blobs.available(FILE)
    transfer.body = PAYLOAD

    saved = blobs.acquire(FILE)
    repeated = blobs.acquire(replace(FILE, name="second.gguf"), offline=True)

    assert saved.read_bytes() == PAYLOAD
    assert saved == repeated
    assert transfer.offsets == [0, 5]
    assert blobs.available(FILE)


@pytest.mark.parametrize("fault", ["ignored", "range", "gated", "redirect", "overflow", "corrupt"])
def test_acquire_does_not_publish_invalid_response(
    blobs: Blobs, transfer: Transfer, fault: str
) -> None:
    transfer.body = PAYLOAD[:5]
    with pytest.raises(Problem):
        blobs.acquire(FILE)
    transfer.body = PAYLOAD
    if fault in ("ignored", "gated", "redirect"):
        transfer.status = {"ignored": 200, "gated": 403, "redirect": 302}[fault]
    if fault == "range":
        transfer.content_range = "bytes 0-9/10"
    if fault == "overflow":
        transfer.body += b"more"
    if fault == "corrupt":
        transfer.body = b"!" * len(PAYLOAD)

    with pytest.raises(Problem) as failure:
        blobs.acquire(FILE)

    assert not blobs.available(FILE)
    if fault == "gated":
        assert failure.value.reason == Reason.DENIED


def test_acquire_refuses_offline_miss_without_staging_or_network(
    blobs: Blobs, transfer: Transfer, tmp_path: Path
) -> None:
    with pytest.raises(Problem) as failure:
        blobs.acquire(FILE, offline=True)

    assert failure.value.reason == Reason.BLOCKED
    assert not transfer.offsets
    assert not list(tmp_path.iterdir())


def test_acquire_refuses_corrupt_cache_without_overwrite(blobs: Blobs, transfer: Transfer) -> None:
    saved = blobs.acquire(FILE)
    saved.chmod(0o600)
    saved.write_bytes(b"!" * FILE.size)

    with pytest.raises(Problem) as failure:
        blobs.acquire(FILE)

    assert failure.value.reason == Reason.CHANGED
    assert transfer.offsets == [0]
    assert saved.read_bytes() != PAYLOAD


def test_acquire_keeps_competitor_bytes_and_verifies_before_reuse(
    tmp_path: Path, transfer: Transfer
) -> None:
    @contextmanager
    def race(file: PinnedFile, offset: int) -> Iterator[Response]:
        with transfer(file, offset) as response:
            (tmp_path / "blobs" / SHA).write_bytes(b"competitor")
            yield response

    blobs = Blobs(tmp_path, lambda: "store", "store", race)
    with pytest.raises(Problem):
        blobs.acquire(FILE)
    assert (tmp_path / "blobs" / SHA).read_bytes() == b"competitor"


def test_acquire_excludes_second_writer_during_transfer(tmp_path: Path, transfer: Transfer) -> None:
    started, release = Event(), Event()

    @contextmanager
    def pause(file: PinnedFile, offset: int) -> Iterator[Response]:
        started.set()
        assert release.wait(5)
        with transfer(file, offset) as response:
            yield response

    blobs = Blobs(tmp_path, lambda: "store", "store", pause)
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(blobs.acquire, FILE)
        assert started.wait(5)
        try:
            with pytest.raises(Problem) as failure:
                blobs.acquire(FILE)
            assert failure.value.reason == Reason.BLOCKED
        finally:
            release.set()
        assert future.result(timeout=5).read_bytes() == PAYLOAD
    assert transfer.offsets == [0]


@pytest.mark.parametrize("fault", ["full", "moved", "cancelled"])
def test_acquire_does_not_publish_when_storage_changes_or_operation_stops(
    tmp_path: Path, transfer: Transfer, fault: str
) -> None:
    active = True

    @contextmanager
    def interrupt(file: PinnedFile, offset: int) -> Iterator[Response]:
        nonlocal active
        if fault == "full":
            raise OSError(28, "fixture")
        active = False
        with transfer(file, offset) as response:
            yield response

    def identity() -> str:
        return "other" if not active and fault == "moved" else "store"

    blobs = Blobs(tmp_path, identity, "store", interrupt)
    with pytest.raises(Problem):
        blobs.acquire(FILE, cancelled=lambda: fault == "cancelled" and not active)
    assert not (tmp_path / "blobs" / SHA).exists()


@pytest.mark.parametrize(
    "fault", ["traversal", "alias", "boolean", "missing", "credentials", "http"]
)
def test_manifest_refuses_untrusted_or_ambiguous_files(fault: str) -> None:
    row: dict[str, object] = {"name": "a", "size": 4, "url": URL, "sha256": SHA}
    values = [row]
    if fault == "alias":
        values.append(dict(row, name="A"))
    if fault == "traversal":
        row["name"] = "../a"
    if fault == "boolean":
        row["size"] = True
    if fault == "missing":
        del row["sha256"]
    if fault == "credentials":
        row["url"] = URL + "?access_token=fixture"
    if fault == "http":
        row["url"] = URL.replace("https:", "http:")

    with pytest.raises(Problem) as failure:
        read_manifest(canonical({"schema": 1, "files": values}).encode())
    assert "fixture" not in str(failure.value)


def test_recover_rechecks_exact_hardlink_pair_after_interrupted_publication(
    blobs: Blobs, transfer: Transfer, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    directory = tmp_path / "blobs"
    stage = directory / (SHA + ".part")
    published = directory / SHA

    def interrupt(*args: object, **kwargs: object) -> None:
        raise OSError("interrupted")

    with monkeypatch.context() as patch:
        patch.setattr(os, "unlink", interrupt)
        with pytest.raises(Problem) as error:
            blobs.acquire(FILE)
    assert error.value.reason == Reason.UNCERTAIN
    assert published.samefile(stage)
    with pytest.raises(Problem):
        blobs.available(FILE)

    blobs.recover(FILE)

    assert not stage.exists()
    assert blobs.available(FILE)
    assert transfer.offsets == [0]


def test_recover_never_deletes_an_external_link_or_corrupt_publication(
    blobs: Blobs, tmp_path: Path
) -> None:
    directory = tmp_path / "blobs"
    directory.mkdir(mode=0o700)
    external = tmp_path / "external"
    external.write_bytes(PAYLOAD)
    external.chmod(0o600)
    (directory / SHA).hardlink_to(external)

    with pytest.raises(Problem):
        blobs.recover(FILE)
    assert external.read_bytes() == PAYLOAD
    assert external.stat().st_nlink == 2


def test_acquire_restarts_from_zero_after_bad_checksum(blobs: Blobs, transfer: Transfer) -> None:
    transfer.body = b"!" * FILE.size
    with pytest.raises(Problem):
        blobs.acquire(FILE)
    transfer.body = PAYLOAD

    saved = blobs.acquire(FILE)

    assert saved.read_bytes() == PAYLOAD
    assert transfer.offsets == [0, 0]

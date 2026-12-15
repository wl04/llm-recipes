from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.storage.blobs import Blobs
from tests.models.test_downloads import FILE, PAYLOAD, SHA, Transfer


@pytest.mark.parametrize("body", [b"old", b"?" * len(PAYLOAD), PAYLOAD])
def test_acquire_preserves_unowned_partial_even_when_the_checksum_matches(
    tmp_path: Path, body: bytes
) -> None:
    transfer = Transfer()
    blobs = Blobs(tmp_path, lambda: "store", "store", transfer)
    blobs.directory.mkdir(mode=0o700)
    foreign = blobs.directory / (SHA + ".part")
    foreign.write_bytes(body)
    foreign.chmod(0o600)

    with pytest.raises(Problem) as error:
        blobs.acquire(FILE)

    assert error.value.reason == Reason.CHANGED
    assert not transfer.offsets
    assert foreign.read_bytes() == body
    assert not (blobs.directory / SHA).exists()


def test_acquire_refuses_replaced_partial_after_a_real_interruption(tmp_path: Path) -> None:
    transfer = Transfer()
    transfer.body = PAYLOAD[:5]
    blobs = Blobs(tmp_path, lambda: "store", "store", transfer)
    with pytest.raises(Problem):
        blobs.acquire(FILE)
    partial = blobs.directory / (SHA + ".part")
    replacement = tmp_path / "elsewhere"
    replacement.write_bytes(transfer.body)
    replacement.chmod(0o600)
    replacement.replace(partial)
    transfer.body = PAYLOAD

    with pytest.raises(Problem) as error:
        blobs.acquire(FILE)

    assert error.value.reason == Reason.CHANGED
    assert transfer.offsets == [0]
    assert partial.read_bytes() == PAYLOAD[:5]


def test_recover_leaves_unowned_pair_untouched_without_a_publication_record(tmp_path: Path) -> None:
    blobs = Blobs(tmp_path, lambda: "store", "store", Transfer())
    blobs.directory.mkdir(mode=0o700)
    partial = blobs.directory / (SHA + ".part")
    partial.write_bytes(PAYLOAD)
    partial.chmod(0o600)
    published = blobs.directory / SHA
    published.hardlink_to(partial)

    with pytest.raises(Problem) as error:
        blobs.recover(FILE)

    assert error.value.reason == Reason.CHANGED
    assert published.samefile(partial)

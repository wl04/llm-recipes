import json
import os
import stat
from pathlib import Path

import pytest

from llm_recipes.application.clients.pi import Entry
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.infrastructure.clients.pi import PiFile

KEY = "llm-recipes-8000"
ENTRY = Entry(8000, "local", 4096, None, False)


def test_reconcile_reports_unknown_provider_without_authorizing_overwrite(tmp_path: Path) -> None:
    path = tmp_path / "models.json"
    path.touch(mode=0o600)
    provider = {**ENTRY.provider(), "apiKey": "!unexecuted-canary"}
    path.write_text(json.dumps({"providers": {KEY: provider}}))
    initial = path.stat()
    observed: list[str] = []
    client = PiFile(path)

    client.reconcile(KEY, observed.append)
    with pytest.raises(Problem) as error:
        client.preview(KEY, observed[0], None)

    assert observed == [digest(provider)]
    assert "canary" not in repr(error.value)
    assert path.stat() == initial
    assert list(tmp_path.iterdir()) == [path]


def test_reconcile_redacts_callback_failure_when_confirmation_is_interrupted(
    tmp_path: Path,
) -> None:
    def interrupted(_observed: str) -> None:
        raise RuntimeError("canary")

    with pytest.raises(Problem) as error:
        PiFile(tmp_path / "models.json").reconcile(KEY, interrupted)

    assert error.value.reason == Reason.UNCERTAIN
    assert "canary" not in repr(error.value)
    assert not list(tmp_path.iterdir())


def test_apply_withholds_confirmation_when_publication_is_changed_before_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    path = tmp_path / "models.json"
    client = PiFile(path)
    change = client.preview(KEY, "", ENTRY)
    observed: list[str] = []
    sync = os.fsync

    def external_edit(fd: int) -> None:
        sync(fd)
        if stat.S_ISDIR(os.fstat(fd).st_mode) and path.exists():
            path.write_text("{}")

    monkeypatch.setattr(os, "fsync", external_edit)
    with pytest.raises(Problem) as error:
        client.apply(change, ENTRY, lambda: None, observed.append)

    assert error.value.reason == Reason.UNCERTAIN
    assert not observed
    assert path.read_text() == "{}"

import json
import os
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import pytest

from llm_recipes.application.benchmarking import Evidence, Plan, Preset
from llm_recipes.application.contracts import Connection, InstanceKey
from llm_recipes.domain.contracts import Problem
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.infrastructure.reports import Reports


@pytest.fixture
def cancelled(tmp_path: Path) -> tuple[Reports, str]:
    store = Store(Roots.resolve(), tmp_path / "authority")
    catalog = Catalog(store, store.initialize())
    reports = Reports(store.roots.data, catalog.identity, catalog)
    intent = str(uuid4())
    path = reports.create(intent) / "results.json"
    path.touch(mode=0o600)
    path.write_bytes(b'{"interrupted":')
    raw = reports.native(intent)
    service = Connection(InstanceKey("local", "daemon", "id"), "local", "demo", 2048, None, ())
    plan = Plan("fixture", "1", Preset("test", ("load",), "1"), service, (), "fixture")
    identity = (("native_sha256", sha256(raw).hexdigest()),)
    record = reports.publish(intent, plan, Evidence("cancelled"), identity, (), None)
    return reports, record.id


def test_export_refuses_populated_directory_before_copying_sensitive_bytes(
    cancelled: tuple[Reports, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports, key = cancelled
    target = tmp_path / "destination"
    mkdir = os.mkdir

    def populate(name: str, mode: int, *, dir_fd: int) -> None:
        mkdir(name, mode, dir_fd=dir_fd)
        (target / "other").touch()

    monkeypatch.setattr(os, "mkdir", populate)

    with pytest.raises(Problem):
        reports.export(key, target)

    assert list(target.iterdir()) == [target / "other"]


def test_export_preserves_cancellation_and_partial_native_bytes_after_write_failure(
    cancelled: tuple[Reports, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reports, key = cancelled
    target = tmp_path / "destination"

    def fail(_fd: int) -> None:
        raise OSError("private error")

    with monkeypatch.context() as patch:
        patch.setattr(os, "fsync", fail)
        with pytest.raises(Problem) as error:
            reports.export(key, target)

    assert "private error" not in str(error.value)
    with pytest.raises(Problem):
        reports.export(key, target)
    second = tmp_path / "second"
    reports.export(key, second)
    assert json.loads((second / "benchmark.json").read_bytes())["result"]["outcome"] == "cancelled"
    assert (second / "results.json").read_bytes() == b'{"interrupted":'

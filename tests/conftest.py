import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


@pytest.fixture(scope="session", autouse=True)
def isolated_launcher_environment(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    # Launcher integration tests can run on a workstation with Pi on PATH.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PI_CODING_AGENT_DIR", str(tmp_path_factory.mktemp("pi") / "agent"))
        patch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path_factory.mktemp("runtime")))
        yield


@pytest.fixture(autouse=True)
def isolated_runtime_prefix(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "runtime-prefix"))
    monkeypatch.setattr("lifecycle_locks._publication_lock_root", lambda: tmp_path / "image-locks")


@pytest.fixture
def owner_only_umask() -> Iterator[None]:
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)

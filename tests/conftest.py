import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "scripts"))


@pytest.fixture(scope="session", autouse=True)
def isolated_pi_directory(tmp_path_factory: pytest.TempPathFactory) -> Iterator[None]:
    # Launcher integration tests can run on a workstation with Pi on PATH.
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("PI_CODING_AGENT_DIR", str(tmp_path_factory.mktemp("pi") / "agent"))
        yield

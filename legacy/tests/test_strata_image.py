"""CPU-only checks for the Strata image probes."""

import re
import runpy
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from unittest.mock import Mock, call

import pytest

CONTAINER = Path(__file__).resolve().parents[1] / "runtimes/strata/container"


def test_docker_build_probes_strata_version_without_invoking_help() -> None:
    dockerfile = (CONTAINER / "Dockerfile").read_text()

    engine_options = re.findall(r"/opt/strata/bin/strata\s+(--[\w-]+)", dockerfile)

    assert engine_options == ["--version"]


def test_check_image_probes_binary_versions_and_hip_on_workstation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    run = Mock()
    read_text = Path.read_text

    def read_lock(
        path: Path,
        encoding: str | None = None,
        errors: str | None = None,
        newline: str | None = None,
    ) -> str:
        if path == Path("/opt/build/versions.lock.json"):
            return "{}"
        return read_text(path, encoding=encoding, errors=errors, newline=newline)

    monkeypatch.setattr(Path, "read_text", read_lock)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setitem(sys.modules, "serve", ModuleType("serve"))
    monkeypatch.setitem(sys.modules, "serve.server", ModuleType("serve.server"))

    runpy.run_path(str(CONTAINER / "check_image.py"))

    run.assert_has_calls(
        [
            call(["/opt/strata/bin/strata", "--version"], check=True),
            call(["/opt/strata/bin/strata-vision", "--version"], check=True),
            call(["/opt/strata/bin/check_hip"], check=True),
        ],
        any_order=True,
    )
    assert run.call_count == 3

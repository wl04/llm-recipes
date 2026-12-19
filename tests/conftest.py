"""Sandbox all active tests. Integration tests inject their own authority directory."""

import socket
from pathlib import Path

import pytest


def pytest_addoption(parser: pytest.Parser) -> None:
    parser.addoption(
        "--proposal-c", action="store_true", help="Fail on Proposal C visual conformance gaps."
    )


@pytest.fixture(autouse=True)
def sandbox(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    for kind in ("STATE", "CACHE", "CONFIG", "DATA"):
        monkeypatch.setenv(f"XDG_{kind}_HOME", str(tmp_path / kind.lower()))
    for key in (
        "LLM_RECIPES_DATA",
        "DOCKER_HOST",
        "DOCKER_CONTEXT",
        "HF_TOKEN",
        "PI_CODING_AGENT_DIR",
    ):
        monkeypatch.delenv(key, raising=False)
    original = socket.socket.connect

    def local_only(sock: socket.socket, address: tuple[object, ...] | str | bytes) -> None:
        if sock.family in (socket.AF_INET, socket.AF_INET6) and (
            not isinstance(address, tuple) or address[0] not in ("127.0.0.1", "::1")
        ):
            raise AssertionError("External network access in a CPU test")
        original(sock, address)

    monkeypatch.setattr(socket.socket, "connect", local_only)

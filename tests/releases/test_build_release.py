"""Assemble synthetic uv outputs without using the network or the developer's cache."""

import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from llm_recipes.infrastructure.releases import distribution
from scripts import build_release
from tests.releases import _distribution as fixture

URL = f"https://files.pythonhosted.org/packages/ab/cd/{'0' * 60}/{fixture.RUNTIME}"


@pytest.fixture
def inputs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> list[str]:
    dist = tmp_path / "dist"
    dist.mkdir()
    fixture.wheels(tmp_path)
    fixture.sdist(dist)
    (tmp_path / fixture.WHEEL).rename(dist / fixture.WHEEL)
    runtime = (tmp_path / fixture.RUNTIME).read_bytes()
    (tmp_path / "pyproject.toml").write_text(f'[project]\nversion = "{fixture.VERSION}"\n')
    (tmp_path / "uv.lock").write_text(
        '[[package]]\nname = "sample-lib"\nversion = "1.0"\n'
        f'wheels = [{{url = "{URL}", hash = "sha256:{fixture.sha(runtime)}", '
        f"size = {len(runtime)}}}]\n"
    )
    exported = (tmp_path / fixture.REQUIREMENTS).read_bytes()
    monkeypatch.setattr(build_release, "ROOT", tmp_path)
    monkeypatch.setattr(
        subprocess, "run", Mock(return_value=subprocess.CompletedProcess(["uv"], 0, exported))
    )
    monkeypatch.setattr("http.client.HTTPSConnection", Mock(side_effect=AssertionError("network")))
    return ["--dist", str(dist), "--output", str(tmp_path / "kit")]


def test_build_release_prints_only_the_manifest_digest_for_an_offline_release(
    inputs: list[str], tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "unrelated-1.0-py3-none-any.whl").write_bytes(b"unused")

    build_release.main([*inputs, "--wheelhouse", str(tmp_path)])

    output = tmp_path / "kit"
    digest = fixture.sha((output / "release.json").read_bytes())
    assert capsys.readouterr().out == f"{digest}\n"
    assert distribution.inspect(output, digest) == distribution.Release(
        fixture.VERSION, digest, 1, 2, 2
    )
    for name in (fixture.REQUIREMENTS, fixture.RUNTIME):
        assert (output / name).read_bytes() == (tmp_path / name).read_bytes()


@pytest.mark.parametrize("source", [[], ["--wheelhouse", ".", "--fetch"], ["--fet"]])
def test_build_release_requires_one_explicit_source_for_runtime_wheels(
    inputs: list[str], source: list[str]
) -> None:
    with pytest.raises(SystemExit, match="2"):
        build_release.main([*inputs, *source])


@pytest.mark.parametrize("failure", ["missing", "symlink", "tampered", "stale", "archive"])
def test_build_release_refuses_invalid_local_inputs_without_fetch_or_publication(
    inputs: list[str], tmp_path: Path, failure: str, capsys: pytest.CaptureFixture[str]
) -> None:
    runtime = tmp_path / fixture.RUNTIME
    if failure == "missing":
        runtime.unlink()
    elif failure == "symlink":
        runtime.symlink_to(runtime.rename(tmp_path / "target"))
    elif failure == "tampered":
        runtime.write_bytes(b"x" * runtime.stat().st_size)
    elif failure == "stale":
        (tmp_path / fixture.REQUIREMENTS).write_bytes(b"")
    else:
        (tmp_path / "dist" / fixture.SDIST).write_bytes(b"invalid archive")

    with pytest.raises(SystemExit, match="2"):
        build_release.main([*inputs, "--wheelhouse", str(tmp_path)])

    assert not (tmp_path / "kit").exists()
    assert not capsys.readouterr().out


def test_build_release_preserves_an_existing_empty_output_directory(
    inputs: list[str], tmp_path: Path
) -> None:
    output = tmp_path / "kit"
    output.mkdir()

    with pytest.raises(SystemExit, match="2"):
        build_release.main([*inputs, "--wheelhouse", str(tmp_path)])

    assert not list(output.iterdir())


@pytest.mark.parametrize("failure", ["host", "hash", "size", "filename", "scheme", "path"])
def test_build_release_refuses_unapproved_lock_entries_before_fetch(
    inputs: list[str], tmp_path: Path, failure: str
) -> None:
    runtime = (tmp_path / fixture.RUNTIME).read_bytes()
    before, after = {
        "host": ("files.pythonhosted.org", "files.pythonhosted.org.invalid"),
        "hash": (fixture.sha(runtime), "1" * 64),
        "size": (f"size = {len(runtime)}", "size = 999999999"),
        "filename": (fixture.RUNTIME, "../" + fixture.RUNTIME),
        "scheme": ("https://", "http://"),
        "path": ("0" * 60, "0" * 56),
    }[failure]
    lock = tmp_path / "uv.lock"
    lock.write_text(lock.read_text().replace(before, after))

    with pytest.raises(SystemExit, match="2"):
        build_release.main([*inputs, "--fetch"])

    assert not (tmp_path / "kit").exists()


@pytest.mark.parametrize("response", ["valid", "redirect", "short", "long", "tampered"])
def test_build_release_accepts_only_exact_locked_bytes_from_a_single_https_response(
    inputs: list[str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch, response: str
) -> None:
    runtime = (tmp_path / fixture.RUNTIME).read_bytes()
    body = {"short": runtime[:-1], "long": runtime + b"!", "tampered": runtime[:-1] + b"!"}
    https = Mock()
    connection = https.return_value
    reply = connection.getresponse.return_value
    reply.status = 302 if response == "redirect" else 200
    reply.read.return_value = body.get(response, runtime)
    monkeypatch.setattr("http.client.HTTPSConnection", https)

    if response == "valid":
        build_release.main([*inputs, "--fetch"])
        assert (tmp_path / "kit" / fixture.RUNTIME).read_bytes() == runtime
    else:
        with pytest.raises(SystemExit, match="2"):
            build_release.main([*inputs, "--fetch"])
        assert not (tmp_path / "kit").exists()

    assert https.call_args.args == ("files.pythonhosted.org",)
    assert 0 < https.call_args.kwargs["timeout"] <= 60
    connection.request.assert_called_once_with(
        "GET", URL.removeprefix("https://files.pythonhosted.org")
    )
    connection.close.assert_called_once()
    if response != "redirect":
        reply.read.assert_called_once_with(len(runtime) + 1)

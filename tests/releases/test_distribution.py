"""Verify and stage only synthetic distributions under the test sandbox."""

import os
import shutil
import stat
import tarfile
import zipfile
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem
from llm_recipes.infrastructure.releases import _install, distribution
from tests.releases import _distribution as fixture


@pytest.fixture
def source(tmp_path: Path) -> Path:
    directory = tmp_path / "source"
    directory.mkdir()
    fixture.wheels(directory)
    fixture.sdist(directory)
    return directory


@pytest.fixture
def uv() -> Path:
    executable = shutil.which("uv")
    assert executable
    return Path(executable).resolve(strict=True)


def test_inspect_returns_exact_identity_for_authenticated_release(source: Path) -> None:
    digest = fixture.manifest(source)

    release = distribution.inspect(source, digest)

    assert (release.version, release.digest) == (fixture.VERSION, digest)
    assert (release.minimum, release.maximum, release.writer) == (1, 3, 2)


@pytest.mark.parametrize(
    "change",
    [
        {"schema": True},
        {"schema": 2},
        {"writer": 4},
        {"minimum": 0},
        {"maximum": 3.0},
        {"version": "../bad"},
        {"version": "1.0"},
        {"unknown": 1},
        {"files": {"../bad": "0" * 64}},
    ],
)
def test_inspect_rejects_invalid_manifest_with_trusted_digest(
    source: Path, change: dict[str, object]
) -> None:
    digest = fixture.manifest(source, **change)

    with pytest.raises(Problem):
        distribution.inspect(source, digest)


def test_inspect_rejects_duplicate_manifest_keys_with_trusted_digest(source: Path) -> None:
    fixture.manifest(source)
    manifest = source / "release.json"
    raw = b'{"schema": 1,' + manifest.read_bytes()[1:]
    manifest.write_bytes(raw)

    with pytest.raises(Problem):
        distribution.inspect(source, fixture.sha(raw))


@pytest.mark.parametrize(
    "change", ["digest", "extra", "missing", "modified", "symlink", "hardlink", "fifo", "large"]
)
def test_inspect_rejects_unauthenticated_or_unsafe_source(source: Path, change: str) -> None:
    digest = fixture.manifest(source)
    wheel = source / fixture.RUNTIME
    if change == "digest":
        digest = "0" * 64
    elif change == "extra":
        (source / "extra").touch()
    elif change == "missing":
        wheel.unlink()
    elif change == "modified":
        wheel.write_bytes(b"changed")
    elif change == "symlink":
        wheel.symlink_to(wheel.rename(source.parent / "original"))
    elif change == "hardlink":
        (source.parent / "copy").hardlink_to(wheel)
    elif change == "fifo":
        wheel.unlink()
        os.mkfifo(wheel)
    else:
        with wheel.open("wb") as stream:
            stream.truncate(1 << 30)

    with pytest.raises(Problem):
        distribution.inspect(source, digest)


@pytest.mark.parametrize("change", ["option", "hash", "duplicate", "unpinned", "extra-wheel"])
def test_inspect_rejects_invalid_runtime_closure_with_trusted_digest(
    source: Path, change: str
) -> None:
    pins = source / fixture.REQUIREMENTS
    text = pins.read_text()
    if change == "option":
        pins.write_text(text + "--index-url https://not-used.invalid\n")
    elif change == "hash":
        pins.write_text(f"sample-lib==1.0 --hash=sha256:{'f' * 64}\n")
    elif change == "duplicate":
        pins.write_text(text * 2)
    elif change == "unpinned":
        pins.write_text(text.replace("==", ">="))
    else:
        (source / "extra-1-py3-none-any.whl").write_bytes((source / fixture.RUNTIME).read_bytes())
    digest = fixture.manifest(source)

    with pytest.raises(Problem):
        distribution.inspect(source, digest)


@pytest.mark.parametrize(
    "kind", ["traversal", "absolute", "link", "duplicate", "identity", "truncated"]
)
def test_inspect_rejects_unsafe_sdist_before_install(source: Path, kind: str) -> None:
    if kind == "identity":
        fixture.sdist(source, version="0.1")
    elif kind == "truncated":
        (source / fixture.SDIST).write_bytes(b"not gzip")
    else:
        path = {
            "traversal": f"{fixture.PROJECT}/../outside",
            "absolute": "/outside",
            "link": f"{fixture.PROJECT}/link",
            "duplicate": f"{fixture.PROJECT}/PKG-INFO",
        }[kind]
        member = tarfile.TarInfo(path)
        if kind == "link":
            member.type = tarfile.SYMTYPE
            member.linkname = "outside"
        fixture.sdist(source, member)
    digest = fixture.manifest(source)

    with pytest.raises(Problem):
        distribution.inspect(source, digest)


@pytest.mark.parametrize("kind", ["traversal", "link", "duplicate", "identity", "truncated"])
def test_inspect_rejects_unsafe_wheel_before_install(source: Path, kind: str) -> None:
    wheel = source / fixture.WHEEL
    if kind == "truncated":
        wheel.write_bytes(b"not zip")
    elif kind == "identity":
        with zipfile.ZipFile(wheel, "w") as archive:
            archive.writestr(
                f"{fixture.PROJECT}.dist-info/METADATA", fixture.metadata("llm-recipes", "0.1")
            )
    else:
        with zipfile.ZipFile(wheel, "a") as archive:
            if kind == "link":
                link = zipfile.ZipInfo("llm_recipes/link")
                link.external_attr = (stat.S_IFLNK | 0o777) << 16
                archive.writestr(link, "outside")
            elif kind == "duplicate":
                with pytest.warns(UserWarning, match="Duplicate"):
                    archive.writestr("llm_recipes/cli.py", "")
            else:
                archive.writestr("../outside", "")
    digest = fixture.manifest(source)

    with pytest.raises(Problem):
        distribution.inspect(source, digest)


def test_stage_installs_private_offline_closure_without_inherited_environment(
    source: Path,
    uv: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("TEST_SECRET", "not-for-subprocesses")
    monkeypatch.setenv("UV_PYTHON", "/unusable")
    monkeypatch.setenv("VIRTUAL_ENV", "/unusable")
    destination = source.parent / "installed release"
    digest = fixture.manifest(source)

    release = distribution.stage(source, digest, destination, uv)

    assert (destination.stat().st_mode & 0o777) == 0o700
    assert (destination / "seal").stat().st_mode & 0o777 == 0o600
    assert (destination / "env/bin/python").is_file()
    assert not (destination / "env/bin/python").is_symlink()
    for path in source.iterdir():
        copied = destination / "release" / path.name
        assert copied.read_bytes() == path.read_bytes()
        assert not copied.samefile(path)
    shutil.rmtree(source)
    assert distribution.verify(destination, digest) == release
    with pytest.raises(Problem):
        distribution.verify(destination, "0" * 64)


def test_stage_seals_release_when_venv_copies_writable_activation_script(
    source: Path, uv: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = _install._run

    def run_with_writable_activation_script(work: Path, command: str, *args: str) -> bytes:
        output = run(work, command, *args)
        if args[:4] == ("-I", "-B", "-m", "venv"):
            (Path(args[-1]) / "bin/Activate.ps1").chmod(0o664)
        return output

    monkeypatch.setattr(_install, "_run", run_with_writable_activation_script)
    destination = source.parent / "destination"
    digest = fixture.manifest(source)

    release = distribution.stage(source, digest, destination, uv)

    assert distribution.verify(destination, digest) == release


def test_stage_preserves_existing_destination_on_conflict(source: Path, uv: Path) -> None:
    destination = source.parent / "destination"
    destination.mkdir()
    digest = fixture.manifest(source)

    with pytest.raises(Problem):
        distribution.stage(source, digest, destination, uv)

    assert not list(destination.iterdir())


def test_stage_rejects_linked_parent_before_creating_destination(source: Path, uv: Path) -> None:
    alias = source.parent / "alias"
    alias.symlink_to(source.parent)
    digest = fixture.manifest(source)

    with pytest.raises(Problem):
        distribution.stage(source, digest, alias / "destination", uv)

    assert not (source.parent / "destination").exists()


@pytest.mark.parametrize("failure", ["dependency", "version", "help", "uv-version"])
def test_stage_refuses_seal_when_install_or_smoke_fails(
    source: Path, uv: Path, failure: str
) -> None:
    if failure == "dependency":
        fixture.wheels(source, requires="missing-dependency>=1")
    elif failure == "version":
        fixture.wheels(source, cli=fixture.CLI.replace('version("llm-recipes")', '"wrong"'))
    elif failure == "help":
        fixture.wheels(source, cli=fixture.CLI.replace('print("usage: llm-recipes")', "return 1"))
    else:
        uv = source.parent / "wrong-uv"
        uv.write_text("#!/bin/sh\necho uv 0.11.19\n")
        uv.chmod(0o700)
    digest = fixture.manifest(source)
    destination = source.parent / "destination"

    with pytest.raises(Problem):
        distribution.stage(source, digest, destination, uv)

    assert not (destination / "seal").exists()


@pytest.mark.parametrize(
    "change", ["replace", "content", "extra", "symlink", "permissions", "seal", "release"]
)
def test_verify_refuses_substitution_without_executing_environment(
    source: Path, uv: Path, change: str
) -> None:
    digest = fixture.manifest(source)
    destination = source.parent / "destination"
    distribution.stage(source, digest, destination, uv)
    python = destination / "env/bin/python"
    marker = source.parent / "executed"
    if change == "replace":
        replacement = source.parent / "copy"
        shutil.copy2(python, replacement)
        replacement.replace(python)
    elif change == "content":
        python.write_text(f"#!/bin/sh\ntouch '{marker}'\n")
    elif change == "extra":
        (destination / "env/unlisted").touch()
    elif change == "symlink":
        python.symlink_to(python.rename(source.parent / "original"))
    elif change == "permissions":
        destination.chmod(0o755)
    elif change == "seal":
        (destination / "seal").write_text("0" * 64)
    else:
        (destination / "release" / fixture.RUNTIME).write_bytes(b"changed")

    with pytest.raises(Problem):
        distribution.verify(destination, digest)
    assert not marker.exists()

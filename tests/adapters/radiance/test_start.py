import subprocess
from pathlib import Path

import pytest

START = Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/radiance/start"
ARGS = ("--model", "/model", "radiance", "1024", "tiny.rad", "yes")
INVALID_ARGUMENTS = (
    (),
    (*ARGS, "--download"),
    ("--draft", *ARGS[1:]),
    (ARGS[0], "/tmp", *ARGS[2:]),
    (*ARGS[:2], "remote", *ARGS[3:]),
    *((*ARGS[:3], n, *ARGS[4:]) for n in ("768", "1025", "266496", "01024", "1+1023", "9" * 90)),
    *((*ARGS[:4], n, ARGS[5]) for n in ("../x.rad", "x'\n    tp: 2.rad", "a.rad\n", "x.gguf")),
    *((*ARGS[:5], n) for n in ("", "X", "-id", "x'", "x\ny", "$(id)", "a" * 129)),
)


@pytest.fixture
def container(tmp_path: Path) -> Path:
    # Redirect only the container filesystem operations to an isolated working directory.
    busybox = tmp_path / "busybox"
    busybox.write_text(
        """#!/bin/sh
set -eu
case "$1" in
    test) shift; test "$1" "${2#/model/}" ;;
    mktemp)
        [ "$2" = /tmp/radiance.XXXXXX ]
        : > radiance.yml
        printf '%s\\n' radiance.yml ;;
    *) exit 1 ;;
esac
"""
    )
    busybox.chmod(0o700)
    engine = tmp_path / "radiance"
    engine.write_text(
        """#!/bin/sh
set -eu
[ "$#" = 2 ] && [ "$1" = --config ] && [ "$2" = radiance.yml ] || exit 1
printf '%s\\n' 'started'
"""
    )
    engine.chmod(0o700)
    return tmp_path


def run(container: Path, args: tuple[str, ...]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ("/bin/sh", str(START), *args),
        text=True,
        cwd=container,
        env={"PATH": str(container)},
        capture_output=True,
        check=False,
        timeout=5,
    )


def test_start_renders_private_fixed_profile_for_local_asset(container: Path) -> None:
    (container / "tiny.rad").write_bytes(b"synthetic")

    result = run(container, ARGS)

    assert result.returncode == 0, result.stderr
    assert result.stdout == "started\n"
    config = container / "radiance.yml"
    assert config.stat().st_mode & 0o077 == 0
    expected = """server:
  host: 0.0.0.0
  port: 8090
models:
  'yes':
    model: '/model/tiny.rad'
    tp: 1
    max-num-seqs: 1
    max-model-len: 1024
    max-num-batched-tokens: 2048
    kv-cache-dtype: i8
    ngram-placement: disk
    mm-max-patches: 0
    checkpoint-slots: 0
    num-speculative-tokens: 0
"""
    assert config.read_text() == expected


@pytest.mark.parametrize("asset", ["missing", "link"])
def test_start_refuses_unavailable_local_file(container: Path, asset: str) -> None:
    if asset == "link":
        (container / "tiny.rad").symlink_to(container / "busybox")

    result = run(container, ARGS)

    assert result.returncode != 0
    assert not (container / "radiance.yml").exists()


@pytest.mark.parametrize("args", INVALID_ARGUMENTS)
def test_start_rejects_unreviewed_arguments_before_writing(
    container: Path, args: tuple[str, ...]
) -> None:
    (container / "tiny.rad").write_bytes(b"synthetic")

    result = run(container, args)

    assert result.returncode == 2
    assert not (container / "radiance.yml").exists()

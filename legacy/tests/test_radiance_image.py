"""CPU-only checks for the Radiance image and native recipe assets."""

import json
import os
import subprocess
from pathlib import Path

import pytest
import yaml
from build_runtime import plan_build

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = ROOT / "runtimes/radiance"
RELEASE = RUNTIME / "releases/v2.9.0"
CONFIG = ROOT / "recipes/radiance-qwen4-35b-a3b-iq4r-v4/config"
DEVICE_PASS = (
    "  rmsnorm                n=4096                      "
    "device   rmsnorm_bf16                 "
    "rel=0.000e+00 max_abs=0.000e+00 max_rel=0.000e+00 tol=2.0e-02 ok (exact)"
)
REFERENCE_PASS = DEVICE_PASS.replace("device", "host").replace("rmsnorm_bf16", "ref_rmsnorm")


def test_plan_build_uses_pinned_base_and_default_probe_for_radiance_release() -> None:
    plan = plan_build(RUNTIME, RELEASE)
    dockerfile = (RUNTIME / "container/Dockerfile").read_text().splitlines()

    assert plan.image == "llm-recipes/radiance-rdna4:v2.9.0"
    assert json.loads(plan.descriptor) == {
        "adapter": "radiance",
        "engine": "radiance",
        "engine_version": "2.9.0",
        "engine_source_version": "v2.9.0",
        "image": plan.image,
    }
    assert json.loads((RUNTIME / "runtime.json").read_text()) == json.loads(plan.descriptor)
    lock = json.loads(plan.versions)
    assert lock == json.loads((RUNTIME / "container/versions.lock.json").read_text())
    assert lock["base_image"] == (
        "docker.io/stilldeadcode/radiance@sha256:"
        "e89e74c1905f7ec25c75a37af7921d4cc0859ee003ac391edb5cb974c5e6df13"
    )
    assert lock["rocm_version"] == "10.1"
    assert lock["architecture"] == "gfx1201"
    assert lock["sources"]["radiance"]["version"] == "v2.9.0"
    assert lock["sources"]["radiance"]["commit"] == "acd90986892f8c6da16342989a24fc4850191d2a"
    assert "FROM ${BASE_IMAGE}" in dockerfile
    assert "COPY versions.lock.json /opt/build/versions.lock.json" in dockerfile
    assert "COPY check_image.sh /opt/radiance-runtime/check_image.sh" in dockerfile
    assert "ENTRYPOINT []" in dockerfile
    assert 'CMD ["/bin/sh", "/opt/radiance-runtime/check_image.sh"]' in dockerfile


def test_recipe_config_pins_one_text_model_for_radiance_release() -> None:
    launch = json.loads((CONFIG / "launch.json").read_text())
    lock = json.loads((CONFIG / "models.lock.json").read_text())
    native = yaml.safe_load((CONFIG / "radiance.yaml").read_text())

    assert launch == {
        "runtime": "radiance/releases/v2.9.0",
        "port": 8090,
        "context": 266240,
        "draft": "off",
        "vision": "off",
    }
    assert lock == {
        "model_id": "qwen4-35b-a3b-radiance-iq4r-v4",
        "repository": "StillDeadcode/qwen4-35b-a3b-iqr-v4",
        "revision": "d9d4be884da6da7b7b80cdc77fd3de6c38202bee",
        "files": [
            {
                "path": "qwen4-35b-a3b-iq4r-v4-df2.rad",
                "size_bytes": 43512446976,
                "sha256": "22a77600f3848e6697bef8ca68754bc30a5f8e51a539c4a38ae07a61c35d2c43",
            }
        ],
    }
    assert native == {
        "server": {"host": "0.0.0.0", "port": 8090},
        "models": {
            "qwen4-35b-a3b": {
                "model": "/models/models/qwen4-35b-a3b-radiance-iq4r-v4/"
                "qwen4-35b-a3b-iq4r-v4-df2.rad",
                "tp": 1,
                "max-num-seqs": 1,
                "max-model-len": 266240,
                "max-num-batched-tokens": 2048,
                "kv-cache-dtype": "i8",
                "ngram-placement": "disk",
                "mm-max-patches": 0,
                "checkpoint-slots": 0,
                "num-speculative-tokens": 0,
            }
        },
    }


def _write_stub(directory: Path, executable: str, script: str) -> None:
    path = directory / executable
    path.write_text(f"#!/bin/sh\nset -eu\n{script}\n")
    path.chmod(0o700)


@pytest.fixture
def shell_env(tmp_path: Path) -> dict[str, str]:
    _write_stub(
        tmp_path,
        "busybox",
        """\
if [ "$1" = timeout ]; then
    printf '%s\\n' "$@" > "$PROBE_ARGV"
    shift 4
    exec "$@"
fi
applet=$1
shift
exec "$applet" "$@"
""",
    )
    return {"PATH": f"{tmp_path}:{os.environ['PATH']}", "PROBE_ARGV": str(tmp_path / "probe.argv")}


def _invoke_probe(
    directory: Path, shell_env: dict[str, str], output: str, exit_status: int
) -> subprocess.CompletedProcess[str]:
    _write_stub(directory, "rad-kbench", 'printf "%s\\n" "$REPLAY_OUTPUT"\nexit "$REPLAY_EXIT"')
    return subprocess.run(
        ["/bin/sh", str(RUNTIME / "container/check_image.sh")],
        env={**shell_env, "REPLAY_OUTPUT": output, "REPLAY_EXIT": str(exit_status)},
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )


@pytest.mark.parametrize("verdict", ["ok", "ok (exact)"], ids=["tolerance", "exact"])
def test_check_image_accepts_device_pass_from_bounded_rmsnorm_replay(
    tmp_path: Path, shell_env: dict[str, str], verdict: str
) -> None:
    output = f"{REFERENCE_PASS}\n{DEVICE_PASS.replace('ok (exact)', verdict)}"

    result = _invoke_probe(tmp_path, shell_env, output, 0)

    assert result.returncode == 0, result.stderr
    assert Path(shell_env["PROBE_ARGV"]).read_text().splitlines() == [
        "timeout",
        "-s",
        "KILL",
        "45",
        "rad-kbench",
        "--fixture",
        "/opt/radiance/share/radiance/kernels.rkb",
        "--kernels",
        "libr4d:libref",
        "--op",
        "rmsnorm",
        "--no-cache",
        "--verbose",
    ]


@pytest.mark.parametrize(
    "output",
    [
        REFERENCE_PASS,
        f"{REFERENCE_PASS}\n\nskipped\n  {'rmsnorm  (no device memory for this case)':70} x1",
        "\n0 checked, 0 passed, 0 failed, 0 skipped, 0 diverged, 0 capped. "
        "worst rel_l2 = 0.000e+00",
        DEVICE_PASS.replace("ok (exact)", "vacuous"),
        DEVICE_PASS.replace("rmsnorm_bf16", "unrelated_bf16"),
    ],
    ids=["reference_only", "skipped_device", "no_case", "vacuous_device", "unrelated_device"],
)
def test_check_image_rejects_success_status_without_a_passed_libr4d_case(
    tmp_path: Path, shell_env: dict[str, str], output: str
) -> None:
    result = _invoke_probe(tmp_path, shell_env, output, 0)

    assert result.returncode != 0
    assert "no passed libr4d rmsnorm device case" in result.stderr


@pytest.mark.parametrize("exit_status", [1, 137], ids=["failed_replay", "deadline"])
def test_check_image_preserves_failure_status_even_with_a_device_pass(
    tmp_path: Path, shell_env: dict[str, str], exit_status: int
) -> None:
    result = _invoke_probe(tmp_path, shell_env, DEVICE_PASS, exit_status)

    assert result.returncode == exit_status
    assert "kernel replay failed" in result.stderr


def test_serve_passes_complete_yaml_in_a_private_file_when_configured(
    tmp_path: Path, shell_env: dict[str, str]
) -> None:
    config = "server:\n  port: 8090\n# Preserve $HOME, $(literal) and %s."
    _write_stub(
        tmp_path,
        "radiance",
        """\
[ "$#" -eq 2 ]
[ "$1" = --config ]
trap 'rm -f -- "$2"' EXIT
[ "$(stat -c '%a' "$2")" = 600 ]
cat "$2"
""",
    )

    result = subprocess.run(
        ["/bin/sh", str(RUNTIME / "scripts/serve.sh")],
        env={**shell_env, "LLM_RECIPES_RADIANCE_CONFIG": config},
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout == config


def test_serve_refuses_to_start_when_config_is_missing(
    tmp_path: Path, shell_env: dict[str, str]
) -> None:
    _write_stub(tmp_path, "radiance", 'printf "radiance was invoked\\n"')

    result = subprocess.run(
        ["/bin/sh", str(RUNTIME / "scripts/serve.sh")],
        env=shell_env,
        check=False,
        capture_output=True,
        text=True,
        timeout=5,
    )

    assert result.returncode != 0
    assert "LLM_RECIPES_RADIANCE_CONFIG" in result.stderr
    assert result.stdout == ""

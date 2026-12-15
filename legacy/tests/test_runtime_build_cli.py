import json
import signal
import subprocess
import sys
import time
from collections.abc import Callable
from pathlib import Path

import build_runtime
import install
import launch
import pytest
import runtime_build_cli
import runtime_build_jobs as jobs
from lifecycle_locks import OperationBusy
from runtime_build_plan import plan_exact_build
from test_runtime_build_jobs import IMAGE_ID, DockerBuild
from test_runtime_build_plan import runtime_checkout as runtime_checkout


def test_apply_uses_saved_preview_and_never_discovers_recipes(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    command = ["build-runtime", "--source", str(runtime_checkout), "--prefix", str(prefix)]
    monkeypatch.setattr(launch, "discover_recipes", lambda *_: pytest.fail("recipe discovery"))
    fake = DockerBuild()
    monkeypatch.setattr(
        runtime_build_cli,
        "run_runtime_build",
        lambda scope, identifier, progress: jobs.run_runtime_build(
            scope, identifier, run=fake.run, capture=fake.capture, progress=progress
        ),
    )
    preview = runtime_checkout.parent / "reviewed.json"
    assert launch.main([*command, "plan", "strata", "--release", "default"]) == 0
    preview.write_text(capsys.readouterr().out)
    assert not prefix.exists()
    assert launch.main([*command, "review", str(preview)]) == 0
    review = json.loads(capsys.readouterr().out)
    with pytest.raises(SystemExit) as missing_approval:
        launch.main([*command, "apply", str(preview), "--plan-sha256", review["plan_sha256"]])
    assert missing_approval.value.code == 2
    assert not prefix.exists()
    capsys.readouterr()

    with pytest.raises(SystemExit) as missing_hash:
        launch.main([*command, "apply", str(preview), "--yes"])
    assert missing_hash.value.code == 2
    assert not prefix.exists()
    capsys.readouterr()

    assert (
        launch.main(
            [*command, "apply", str(preview), "--plan-sha256", review["plan_sha256"], "--yes"]
        )
        == 0
    )

    result = capsys.readouterr()
    job = json.loads(result.out)
    assert job["image_id"] == IMAGE_ID
    assert job["plan_sha256"] == review["plan_sha256"]
    assert job["identifier"] in result.err


def test_apply_runs_gated_waiter_against_fake_docker(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = runtime_checkout.parent / "runtime prefix"
    preview = runtime_checkout.parent / "reviewed.json"
    fake_sudo = runtime_checkout.parent / "sudo"
    image_metadata = runtime_checkout.parent / "image.json"
    fake_sudo.write_text(
        f"#!{sys.executable}\n"
        + f"""
import json
import sys
from itertools import pairwise
from pathlib import Path

args = sys.argv[1:]
metadata = Path({str(image_metadata)!r})
image_id = {IMAGE_ID!r}
if args[:2] == ["docker", "build"]:
    assert "--tag" not in args
    assert Path(args[-1], "versions.lock.json").is_file()
    labels = dict(value.split("=", 1) for flag, value in pairwise(args) if flag == "--label")
    Path(args[args.index("--iidfile") + 1]).write_text(image_id)
    metadata.write_text(json.dumps([{{"Id": image_id, "Config": {{"Labels": labels}}}}]))
    print("fake Docker build complete")
else:
    assert args == ["-n", "docker", "image", "inspect", image_id]
    print(metadata.read_text())
"""
    )
    fake_sudo.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_sudo.parent), prepend=":")
    command = [
        sys.executable,
        str(build_runtime.ROOT / "scripts/launch.py"),
        "build-runtime",
        "--source",
        str(runtime_checkout),
        "--prefix",
        str(prefix),
    ]
    planned = subprocess.run(
        [*command, "plan", "strata", "--release", "default"],
        check=True,
        capture_output=True,
        timeout=15,
    )
    preview.write_bytes(planned.stdout)

    applied = subprocess.run(
        [
            *command,
            "apply",
            str(preview),
            "--plan-sha256",
            json.loads(planned.stdout)["plan_sha256"],
            "--yes",
        ],
        check=True,
        capture_output=True,
        timeout=15,
    )

    job = json.loads(applied.stdout)
    assert job["image_id"] == IMAGE_ID
    assert Path(job["log"]).read_text() == "fake Docker build complete\n"


def test_plan_checks_installed_worktree_stamp_and_defaults_to_its_prefix(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = runtime_checkout.parent / "nondefault installation"
    app = prefix / "app"
    install.build_snapshot(runtime_checkout, app)
    monkeypatch.setattr(launch, "ROOT", app)
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(runtime_checkout.parent / "unrelated prefix"))

    status = launch.main(
        [
            "build-runtime",
            "--source",
            str(runtime_checkout),
            "plan",
            "strata",
            "--release",
            "default",
        ]
    )

    output = capsys.readouterr()
    assert status == 0
    payload = json.loads(output.out)
    assert payload["review"]["prefix"] == str(prefix)
    assert payload["review"]["checkout"] == str(runtime_checkout)
    assert payload["plan"]["installation_stamp"]
    assert not (prefix / "operations").exists()


def test_apply_refuses_replaced_preview_with_different_reviewed_sha256(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    command = ["build-runtime", "--source", str(runtime_checkout), "--prefix", str(prefix)]
    preview = runtime_checkout.parent / "reviewed.json"
    assert launch.main([*command, "plan", "strata", "--release", "default"]) == 0
    preview.write_text(capsys.readouterr().out)
    assert launch.main([*command, "review", str(preview)]) == 0
    approved = json.loads(capsys.readouterr().out)["plan_sha256"]
    assert launch.main([*command, "plan", "strata", "--release", "default", "--max-jobs", "2"]) == 0
    preview.write_text(capsys.readouterr().out)
    monkeypatch.setattr(
        runtime_build_cli, "run_runtime_build", lambda *_args, **_kw: pytest.fail("Docker")
    )

    assert launch.main([*command, "apply", str(preview), "--plan-sha256", approved, "--yes"]) == 1

    assert "reviewed --plan-sha256" in capsys.readouterr().err
    assert not prefix.exists()


def wait_for(check: Callable[[], bool], *, timeout: float, message: str) -> None:
    deadline = time.monotonic() + timeout
    while not check():
        if time.monotonic() >= deadline:
            pytest.fail(message)
        time.sleep(0.02)


def test_apply_requests_cancellation_when_frontend_receives_interrupt(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    preview = runtime_checkout.parent / "reviewed.json"
    ready = runtime_checkout.parent / "client-ready"
    stopped = runtime_checkout.parent / "client-stopped"
    fake_sudo = runtime_checkout.parent / "sudo"
    fake_sudo.write_text(
        f"#!{sys.executable}\n"
        + f"""
import signal
import sys
from pathlib import Path

assert sys.argv[1:3] == ["docker", "build"]

def stop(signum, frame):
    Path({str(stopped)!r}).touch()
    sys.exit(130)

signal.signal(signal.SIGTERM, stop)
signal.alarm(8)
Path({str(ready)!r}).touch()
signal.pause()
"""
    )
    fake_sudo.chmod(0o700)
    monkeypatch.setenv("PATH", str(fake_sudo.parent), prepend=":")
    plan = plan_exact_build(runtime_checkout, prefix, "strata", "default")
    preview.write_bytes(plan.to_json())
    command = [
        sys.executable,
        str(build_runtime.ROOT / "scripts/launch.py"),
        "build-runtime",
        "--source",
        str(runtime_checkout),
        "--prefix",
        str(prefix),
    ]

    with subprocess.Popen(
        [*command, "apply", str(preview), "--plan-sha256", plan.fingerprint, "--yes"],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as apply:
        wait_for(ready.is_file, timeout=5, message="fake Docker client did not start")
        apply.send_signal(signal.SIGINT)
        _, stderr = apply.communicate(timeout=5)
        assert apply.returncode == 130, stderr
    identifier = stderr.split("Runtime build job: ", 1)[1].splitlines()[0]
    scope = jobs.BuildScope(runtime_checkout, prefix)
    attempt = jobs.runtime_build_status(scope, identifier).attempt_directory(scope)
    assert (attempt / "cancel").is_file()
    wait_for(stopped.is_file, timeout=5, message="fake Docker client did not stop")

    def reconcile() -> bool:
        try:
            return jobs.reconcile_runtime_build(scope, identifier).state == "cancelled"
        except OperationBusy:
            return False

    wait_for(reconcile, timeout=5, message="interrupted job was not reconciled")

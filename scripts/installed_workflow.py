"""CPU-only smoke driver for the isolated wheel, without a development import path."""

import hashlib
import json
import struct
import sys
from contextlib import redirect_stdout
from dataclasses import replace
from io import StringIO
from pathlib import Path
from typing import Any
from unittest.mock import patch

from llm_recipes import bootstrap, cli, worker
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.infrastructure.database.catalog import Catalog


def decoded(content: bytes | str) -> dict[str, Any]:
    try:
        result = json.loads(content)
    except (UnicodeError, json.JSONDecodeError) as exc:
        raise AssertionError("Invalid JSON in the installed workflow") from exc
    assert isinstance(result, dict)
    return result


def stage_bundle(root: Path) -> str:
    root.mkdir()
    files: list[dict[str, object]] = []
    for name, role, raw in (
        ("Dockerfile", "build", b"FROM scratch"),
        ("start", "helper", b"not executable"),
    ):
        path = root / name
        path.write_bytes(raw)
        path.chmod(0o644)
        files.append(
            {
                "path": name,
                "role": role,
                "size": len(raw),
                "sha256": hashlib.sha256(raw).hexdigest(),
                "mode": 0o644,
            }
        )
    manifest = {
        "schema": 1,
        "interface": 1,
        "family": "fixture",
        "release": "1.0",
        "platform": "linux/amd64",
        "architecture": "test",
        "features": [],
        "compatibility": "cpu-fixture",
        "bases": [],
        "files": files,
    }
    raw = json.dumps(manifest).encode()
    path = root / "manifest.json"
    path.write_bytes(raw)
    path.chmod(0o644)
    return hashlib.sha256(raw).hexdigest()


def exercise(home: Path) -> None:
    authority = home / "test-authority"
    app = launcher(None, True, authority=authority)
    store = app.store.identity()
    catalog = Catalog(app.store, store)

    def invoke(*args: str) -> dict[str, object]:
        out = StringIO()
        with redirect_stdout(out):
            status = cli.main(["--offline", "--json", *args], authority=authority)
        assert status == 0, out.getvalue()
        value: dict[str, object] = decoded(out.getvalue())["result"]
        return value

    def approve(key: str, *args: str) -> None:
        review = invoke(*args, "--dry-run")
        assert not review["blockers"]
        assert app.jobs.inspect_submission(key) is None
        receipt = invoke(*args, "--approve", str(review["digest"]), "--submission-id", key)
        assert invoke("jobs", "submission", key) == receipt
        job_id = str(receipt["job_id"])
        # Injected authorities cannot auto-launch the production process.
        assert invoke("jobs", "show", job_id)["state"] == "queued"
        assert worker.main([store, "1", job_id, "1"], authority=authority) == 0
        assert invoke("jobs", "show", job_id)["state"] == "succeeded"

    model = home / "tiny.safetensors"
    header = b'{"w":{"dtype":"F32","shape":[1],"data_offsets":[0,4]}}'
    model.write_bytes(struct.pack("<Q", len(header)) + header + bytes(4))
    approve("reference", "models", "add", str(model))
    (variant,) = catalog.list(Kind.VARIANT)
    assert app.materials(store).variant(variant.id).format == "safetensors"
    assert not catalog.list(Kind.ARTIFACT)[0].ownership

    staged = home / "staged"
    sha = stage_bundle(staged)
    approve("materialize", "runtimes", "install", str(staged), "--digest", sha)
    staged.rename(home / "unavailable")
    (release,) = catalog.list(Kind.RELEASE)
    bundle = app.materials(store).release(release.id)
    assert bundle.source == app.store.roots.data / "bundles" / sha
    assert (bundle.source / "start").read_bytes() == b"not executable"
    assert catalog.list(Kind.INSTALLATION) == ()


def isolation(event: str, args: tuple[object, ...]) -> None:
    if event in {"socket.connect", "subprocess.Popen", "os.system"}:
        raise AssertionError(f"Unexpected external execution: {event}")
    if (
        event in {"open", "os.listdir", "os.scandir", "os.chdir"}
        and isinstance(args[0], str)
        and Path(args[0]).resolve().is_relative_to(checkout)
    ):
        raise AssertionError("Checkout access from installed workflow")


def workflow(home: Path, phase: str, family: str) -> None:
    from llm_recipes.benchmarks.installation import Tool
    from llm_recipes.infrastructure.consumer import Consumer
    from tests.adapters.strata.fixture import gguf
    from tests.adapters.tabbyapi.fixture import write_model
    from tests.benchmarks.fixture import USAGE, native
    from tests.instances.external import DEVICE, External, Hardware

    runner = External()
    calls: list[str] = []

    def request(port: int, path: str, body: bytes) -> bytes:
        assert port == 5190
        assert any(p.status == "running" for p in runner.processes.values())
        calls.append(path)
        if path == "/v1/models":
            assert not body
            return b'{"data":[{"id":"installed-api"}]}'
        assert path == "/v1/chat/completions"
        assert decoded(body)["model"] == "installed-api"
        if decoded(body).get("stream"):
            assert decoded(body)["stream_options"]["include_usage"]
            return (
                b'data: {"model":"installed-api","choices":[{"delta":{"content":"ok"}}]}\n\n'
                b'data: {"model":"installed-api","choices":[{"delta":{},'
                b'"finish_reason":"stop"}]}\n\n'
                + USAGE.replace(b"model-id", b"installed-api")
                + b"data: [DONE]\n\n"
            )
        return (
            b'{"model":"installed-api","choices":[{"finish_reason":"stop",'
            b'"message":{"role":"assistant","content":"Hello"}}]}'
        )

    def isolated(data: Path | None, offline: bool, *, authority: Path) -> Launcher:
        assert authority == home / "test-authority"
        return replace(
            launcher(data, offline, authority=authority, host=Hardware(home), run=runner),
            verifier=Verifier(request),
        )

    authority = home / "test-authority"
    app = isolated(None, False, authority=authority)
    catalog = Catalog(app.store, app.store.identity())

    def invoke(*args: str, refused: bool = False) -> dict[str, Any]:
        out = StringIO()
        with redirect_stdout(out), patch.object(bootstrap, "launcher", isolated):
            status = cli.main(["--json", *args], authority=authority)
        assert status in ((2, 3) if refused else (0,)), (args, out.getvalue())
        return dict(decoded(out.getvalue())["error" if refused else "result"])

    def submit(key: str, *args: str) -> str:
        review = invoke(*args, "--dry-run")
        assert not review["blockers"]
        assert review["steps"]
        receipt = invoke(*args, "--approve", review["digest"], "--submission-id", key)
        assert receipt["disposition"] == "queued"
        return str(receipt["job_id"])

    def finish(job_id: str) -> None:
        job = app.run_worker(job_id, 1)
        assert job.state == JobState.SUCCEEDED, job.progress

    source = home / "release"
    if phase == "queue":
        if family == "strata":
            model = home / "arbitrary.gguf"
            model.write_bytes(gguf())
        elif family == "tabbyapi":
            model = write_model(home / "selected", split=True)
        else:
            model = home / "selected.rad"
        prior = catalog.list(Kind.VARIANT)
        finish(submit("model", "models", "add", str(model)))
        (variant,) = [v for v in catalog.list(Kind.VARIANT) if v not in prior]
        install = ("runtimes", "install", str(source), "--digest")
        sha = sys.argv[4]
        invoke(*install, "0" * 64, refused=True)
        helper = source / "start"
        helper.rename(home / "missing")
        invoke(*install, sha, refused=True)
        (home / "missing").rename(helper)
        manifest = source / "manifest.json"
        content = manifest.read_bytes()
        manifest.write_text(json.dumps({**decoded(content), "interface": 999}))
        invoke(*install, hashlib.sha256(manifest.read_bytes()).hexdigest(), refused=True)
        manifest.write_bytes(content)
        finish(submit("runtime", *install, sha))
        source.rename(home / "retired-source")
        (release,) = [r for r in catalog.list(Kind.RELEASE) if r.label != "1.0"]
        profile = invoke(
            "profiles",
            "create",
            "--name",
            "Installed",
            "--model",
            variant.id,
            "--release",
            release.id,
            "--device",
            DEVICE.claim,
            "--port",
            "5190",
            "--served-id",
            "installed-api",
        )
        job = submit("prepare", "prepare", profile["id"])
        assert invoke("jobs", "show", job)["state"] == "queued"
        assert not runner.effects
        assert not calls
        return

    assert phase == "resume"
    assert not source.exists()
    (row,) = invoke("profiles", "list")["rows"]
    profile_id = row["key"]
    queued = invoke("jobs", "submission", "prepare")["job_id"]
    saved = invoke("jobs", "show", queued)
    assert saved["state"] == "queued"
    assert saved["review"]["target"] == profile_id
    assert not runner.effects
    finish(queued)
    conversion = ["create", "start"] if family == "strata" else []
    assert runner.effects == ["pull", "build", *conversion]
    repeat = invoke("--offline", "prepare", profile_id)
    assert not repeat["steps"]
    assert not repeat["blockers"]
    runner.lost = "start"
    start = submit("serve", "start", profile_id)
    uncertain = app.run_worker(start, 1)
    assert uncertain.state == JobState.UNCERTAIN
    runner.lost = ""
    assert invoke("jobs", "reconcile", start)["state"] == "succeeded"
    assert runner.effects.count("start") == 1 + int(family == "strata")
    (instance,) = invoke("instances", "list")["rows"]
    assert instance["state"] == "Ready"
    assert "/v1/chat/completions" not in calls
    key = instance["key"]
    invoke("profiles", "edit", profile_id, "--revision", "1", "--settings", '{"context":2048}')
    context = {"strata": 8192, "tabbyapi": 4096, "radiance": 266240}[family]
    assert invoke("connect", key)["context"] == context
    finish(submit("check", "verify", key))
    assert calls.count("/v1/chat/completions") == 1
    assert invoke("logs", key)["lines"] == ["loading", "ready"]
    benchmark = ("benchmark", "run", key)
    missing = invoke(*benchmark, refused=True)
    assert missing["reason"] == "missing", missing

    def load(argv: tuple[str, ...], root: Path, cancelled: object, guard: object) -> int:
        assert argv[:5] == ("/fixture", "run", "--decode", "--quick", "--no-update-check")
        assert callable(guard)
        assert callable(cancelled)
        assert not cancelled()
        guard()
        url = argv[argv.index("--endpoint") + 1]
        assert url == "http://127.0.0.1:5190/v1"
        assert dict(invoke("endpoints", "list")["rows"][0]["details"])["leases"]
        target = root / "results.json"
        target.write_bytes(native(url, "installed-api", context))
        target.chmod(0o600)
        return 0

    with (
        patch.object(Tool, "inspect", return_value=(("/fixture",), "f" * 64)),
        patch.object(Consumer, "run", side_effect=load) as child,
    ):
        finish(submit("measure", *benchmark))
        child.assert_called_once()
    (report,) = invoke("reports", "list")["reports"]
    assert invoke("reports", "show", report["id"])["result"]["outcome"] == "complete"
    invoke("reports", "export", report["id"], "--output", str(home / "results"))
    assert (home / "results/results.json").is_file()
    proc = runner.processes[dict(instance["details"])["container"]]
    original = proc.id
    proc.id = "e" * 64
    for command in ("stop", "connect", "logs"):
        invoke(command, key, refused=True)
    assert "stop" not in runner.effects
    proc.id = original
    (home / ".pi/agent").mkdir(mode=0o700, parents=True)
    finish(submit("pi", "clients", "pi", key))
    finish(submit("stop", "stop", key))
    assert not invoke("instances", "list")["rows"]
    (reserved,) = invoke("endpoints", "list")["rows"]
    assert reserved["state"] == "Reserved"
    replacement = invoke("start", profile_id)
    invoke(
        "start",
        profile_id,
        "--approve",
        replacement["digest"],
        "--submission-id",
        "blocked",
        refused=True,
    )
    finish(
        submit(
            "release", "endpoints", "release", reserved["key"], "--revision", reserved["revision"]
        )
    )
    assert not invoke("endpoints", "list")["rows"]
    assert proc.status == "exited"
    assert runner.effects.count("stop") == 1


if __name__ == "__main__":
    if not __debug__ or not sys.flags.isolated:
        raise SystemExit("Run through scripts/check_distribution.py with assertions enabled")
    assert Path(cli.__file__).is_relative_to(sys.prefix)
    assert Path.home() == Path.cwd()
    assert Path.home().parent == Path(sys.prefix).parent
    checkout = Path(sys.argv[2])
    assert all(not Path(item).is_relative_to(checkout) for item in sys.path)
    sys.addaudithook(isolation)
    if sys.argv[1] == "inventory":
        exercise(Path.home())
    else:
        sys.path.append(str(Path(__file__).resolve().parents[1]))
        selected = sys.argv[3]
        if selected == "radiance":
            from llm_recipes.adapters.radiance import adapter
            from tests.adapters.radiance.fixture import create_model

            sample = Path.home() / "selected.rad"
            if sys.argv[1] == "queue":
                create_model(sample)
            pin = (sample.stat().st_size, hashlib.sha256(sample.read_bytes()).hexdigest())
            with patch.object(adapter, "MODEL_PIN", pin):
                workflow(Path.home(), sys.argv[1], selected)
        else:
            workflow(Path.home(), sys.argv[1], selected)

from __future__ import annotations

import json
import os
import shutil
import socketserver
import subprocess
import tempfile
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from threading import Thread
from urllib.parse import unquote, urlsplit

import build_runtime
import lifecycle_locks
import pinned_device
import pinned_docker
import pinned_runtime_jobs as pinned
import preparation_recovery
import pytest
import recipe_preparation
from docker_endpoint import DockerEngine
from launcher import Recipe
from preparation_jobs import read_job, read_worker_result
from preparation_recovery import iter_jobs, reconcile_job, require_no_interrupted_jobs
from preparation_runner import StageFailed, run_waited_command
from radiance_gpu import RadianceDevice
from readiness import ReadinessFinding, ReadinessReport
from serving_engines import CREATION_LABEL, engine_observations, serving_creations

ROOT = Path(__file__).resolve().parents[1]
FAMILY = "strata"
IMAGE = "sha256:" + "a" * 64
OTHER_IMAGE = "sha256:" + "b" * 64


class LocalDocker:
    def __init__(self) -> None:
        self.target: str | None = None
        self.temporary: dict[str, str] = {}
        self.fingerprint = ""
        self.tag = ""
        self.commands: list[str] = []
        self.competing_image = False
        self.lose_tag_acknowledgement = False
        self.tag_requests = 0
        self.models_ready = False
        self.unavailable = False
        self.daemon = "test-daemon"
        self.endpoint = ""
        self.probe_config: dict[str, object] = {}
        self.probe_requests: list[str] = []
        self.probe_failure: str | None = None
        self.on_final_inspection: Callable[[], None] | None = None
        self.on_retirement: Callable[[], None] | None = None
        self.close_after_reply = False

    def capture(self, command: list[str]) -> subprocess.CompletedProcess[str]:
        assert command[:5] == ["sudo", "-n", "docker", "--host", self.endpoint]
        if command[5:7] == ["image", "rm"]:
            del self.temporary[command[-1]]
            return subprocess.CompletedProcess(command, 0, "", "")
        assert command[5:7] == ["image", "inspect"]
        reference = command[-1]
        if self.unavailable:
            return subprocess.CompletedProcess(command, 1, "", "Cannot inspect Docker")
        identity = self.temporary.get(reference)
        if reference in self.temporary.values():
            identity = reference
        if reference in {self.tag, self.target}:
            identity = self.target
        if identity is None:
            return subprocess.CompletedProcess(command, 1, "", f"No such image: {reference}")
        labels = {
            build_runtime.BUILD_INPUTS_LABEL: self.fingerprint,
            build_runtime.BUILD_TARGET_LABEL: self.tag,
        }
        return subprocess.CompletedProcess(
            command, 0, json.dumps({"Id": identity, "Config": {"Labels": labels}}), ""
        )

    def wait(
        self,
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        self.commands.append(name)
        if name == "publish":
            assert Path(command[1]).name == "pinned_docker.py"
            assert command[2] == self.endpoint
            return run_waited_command(directory, name, command, record_process, guards, progress)
        assert command[:4] == ("docker", "--host", self.endpoint, "build")
        result = run_waited_command(
            directory, name, ("/bin/echo", name), record_process, guards, progress
        )
        assert result[1] == 0
        if name == "build":
            Path(command[command.index("--iidfile") + 1]).write_text(IMAGE)
            self.temporary[command[command.index("--tag") + 1]] = IMAGE
            if self.competing_image:
                self.target = OTHER_IMAGE
        return result

    def docker_request(self, method: str, url: str, payload: str) -> tuple[int, str]:
        path = unquote(urlsplit(url).path)
        if path == "/info":
            return 200, json.dumps({"ID": self.daemon})
        if path == "/_ping":
            return 200, "OK"
        if path.startswith("/containers/"):
            return self.probe_request(method, path, payload)
        assert path.startswith("/images/")
        reference = path.removeprefix("/images/")
        if method == "DELETE":
            del self.temporary[reference]
            if self.on_retirement is not None:
                self.on_retirement()
            return 200, "[]"
        if method == "POST":
            assert reference == f"{IMAGE}/tag"
            self.tag_requests += 1
            self.target = IMAGE
            if self.lose_tag_acknowledgement:
                return 500, "lost publication acknowledgement"
            return 201, ""
        reference = reference.removesuffix("/json")
        result = self.capture(
            DockerEngine(self.endpoint, False).argv("image", "inspect", reference)
        )
        if reference == self.tag and self.on_final_inspection is not None:
            self.on_final_inspection()
        return (
            (404, json.dumps({"message": result.stderr}))
            if result.returncode
            else (200, result.stdout)
        )

    def probe_request(self, method: str, path: str, payload: str) -> tuple[int, str]:
        step = path.rsplit("/", 1)[1] if method != "DELETE" else "remove"
        self.probe_requests.append(step)
        if self.probe_failure == "create" and step == "create":
            return 500, "lost create acknowledgement"
        if self.probe_failure == "wait-and-remove" and step in {"wait", "remove"}:
            return 500, "unavailable"
        if step == "create":
            self.probe_config = json.loads(payload)
            return 201, json.dumps({"Id": "c" * 64})
        if step == "json":
            return 200, json.dumps({"Id": "c" * 64, "Image": IMAGE, "Config": self.probe_config})
        if step == "wait":
            return 200, json.dumps({"StatusCode": 0})
        return 204, ""


class LocalDockerServer(socketserver.ThreadingUnixStreamServer):
    def __init__(self, path: str, docker: LocalDocker) -> None:
        self.docker = docker
        super().__init__(path, LocalDockerHandler)


class LocalDockerHandler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def handle_request(self) -> None:
        assert isinstance(self.server, LocalDockerServer)
        payload = self.rfile.read(int(self.headers.get("Content-Length", "0"))).decode()
        status, content = self.server.docker.docker_request(self.command, self.path, payload)
        body = content.encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        if self.server.docker.close_after_reply:
            self.send_header("Connection", "close")
            self.close_connection = True
        self.end_headers()
        self.wfile.write(body)

    do_GET = handle_request
    do_POST = handle_request
    do_DELETE = handle_request

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextmanager
def running_docker(path: str, docker: LocalDocker) -> Iterator[None]:
    with LocalDockerServer(path, docker) as server:
        thread = Thread(target=server.serve_forever, kwargs={"poll_interval": 0.01})
        thread.start()
        try:
            yield
        finally:
            server.shutdown()
            thread.join(timeout=5)


@pytest.fixture
def installation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> Iterator[tuple[Path, LocalDocker]]:
    app = tmp_path / "app"
    shutil.copytree(ROOT / "runtimes" / FAMILY, app / "runtimes" / FAMILY)
    # The installed snapshot need not have come from a Git checkout.
    (app / "VERSION").write_text(
        json.dumps({"repo_commit": None, "repo_dirty": None, "installed_at": "2026-01-01"})
    )
    monkeypatch.setattr(lifecycle_locks, "_publication_lock_root", lambda: tmp_path / "tag-locks")

    def unexpected_git(*args: object) -> None:
        pytest.fail("Pinned preparation must not look up a Git checkout")

    monkeypatch.setattr(build_runtime, "repository_revision", unexpected_git)
    docker = LocalDocker()
    plan = build_runtime.plan_build(app / "runtimes" / FAMILY, app / "runtimes" / FAMILY)
    docker.fingerprint = plan.fingerprint
    docker.tag = plan.image
    with tempfile.TemporaryDirectory(prefix="lr-docker-") as directory:
        socket_path = str(Path(directory) / "test.sock")
        docker.endpoint = f"unix://{socket_path}"
        monkeypatch.setattr(
            DockerEngine,
            "current",
            lambda *, interactive: DockerEngine(docker.endpoint, interactive),
        )
        monkeypatch.setattr(DockerEngine, "identity", lambda self: docker.daemon)
        with running_docker(socket_path, docker):
            yield tmp_path, docker


@pytest.mark.parametrize("competing_image", [False, True])
def test_prepare_pinned_runtime_records_actual_publication_or_reuse(
    installation: tuple[Path, LocalDocker], competing_image: bool
) -> None:
    prefix, docker = installation
    docker.competing_image = competing_image
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    result = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert not (prefix / "app" / ".git").exists()
    assert not (prefix / "app" / "recipes").exists()
    assert result.state == ("reused" if competing_image else "built")
    assert result.image_id == (OTHER_IMAGE if competing_image else IMAGE)
    assert docker.commands == (["build"] if competing_image else ["build", "publish"])
    assert pinned.list_pinned_jobs(prefix) == (result,)
    assert pinned.list_pinned_jobs(prefix / "other-prefix") == ()
    assert pinned.read_pinned_job(prefix, result.identifier) == result


@pytest.mark.parametrize("conflict", [False, True])
def test_prepare_pinned_runtime_preserves_competitor_at_final_worker_gate(
    installation: tuple[Path, LocalDocker], conflict: bool
) -> None:
    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    def compete() -> None:
        docker.target = OTHER_IMAGE
        if conflict:
            docker.fingerprint = "f" * 64

    docker.on_final_inspection = compete

    result = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert (result.state, result.image_id) == (
        ("failed", None) if conflict else ("reused", OTHER_IMAGE)
    )
    assert result.publish_worker is not None
    assert docker.commands == ["build", "publish"]
    assert docker.target == OTHER_IMAGE
    assert not docker.tag_requests
    assert not result.unresolved


@pytest.mark.parametrize("damage", [False, True])
def test_reconcile_pinned_job_requires_skipped_publication_receipt_after_lost_frontend(
    installation: tuple[Path, LocalDocker], damage: bool
) -> None:
    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    docker.on_final_inspection = lambda: setattr(docker, "target", OTHER_IMAGE)

    def wait(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        result = docker.wait(directory, name, command, record_process, guards, progress)
        if name == "publish":
            raise SystemExit("Lost frontend")
        return result

    with pytest.raises(SystemExit, match="Lost frontend"):
        pinned.prepare_pinned_runtime(review, wait=wait, capture=docker.capture)
    [job] = pinned.list_pinned_jobs(prefix)
    directory = prefix / pinned.JOB_DIRECTORY / job.identifier

    if damage:
        (directory / "publish-skipped.json").unlink()
        with pytest.raises(ValueError, match="publication"):
            pinned.reconcile_pinned_job(prefix, job.identifier, capture=docker.capture)
        assert pinned.read_pinned_job(prefix, job.identifier).unresolved
    else:
        result = pinned.reconcile_pinned_job(prefix, job.identifier, capture=docker.capture)
        assert result.state == "stopped"
        assert result.image_id is None
    assert (directory / "staging/container").is_dir()
    assert not docker.tag_requests


def test_prepare_pinned_runtime_rejects_oversized_record_before_creating_history(
    installation: tuple[Path, LocalDocker],
) -> None:
    from dataclasses import replace

    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    oversized = replace(review, plan=replace(review.plan, image="x" * 16_384 + ":pinned"))

    with pytest.raises(ValueError, match="record is too large"):
        pinned.prepare_pinned_runtime(oversized, wait=docker.wait, capture=docker.capture)

    assert pinned.list_pinned_jobs(prefix) == ()
    assert not docker.commands


def test_prepare_pinned_runtime_preserves_history_and_log_when_diagnostic_is_long(
    installation: tuple[Path, LocalDocker],
) -> None:
    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    diagnostic = "inspection failed: " + "\U0001f6d1" * 6000 + " end of diagnostic"

    def unavailable(command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(command, 1, "", diagnostic)

    result = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=unavailable)

    assert result.state == "failed"
    assert pinned.list_pinned_jobs(prefix) == (result,)
    assert "inspection failed" in result.detail
    assert "end of diagnostic" not in result.detail
    assert "end of diagnostic" in pinned.read_pinned_log(prefix, result.identifier)
    assert not docker.commands


def test_list_pinned_jobs_preserves_history_when_the_saved_socket_is_redirected(
    installation: tuple[Path, LocalDocker],
) -> None:
    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    result = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)
    saved_socket = Path(docker.endpoint.removeprefix("unix://"))

    saved_socket.rename(saved_socket.with_name("replacement.sock"))
    saved_socket.symlink_to(saved_socket.with_name("replacement.sock"))

    assert pinned.read_pinned_job(prefix, result.identifier) == result
    assert pinned.list_pinned_jobs(prefix) == (result,)


def test_prepare_pinned_runtime_reuses_without_a_build_when_reviewed_image_exists(
    installation: tuple[Path, LocalDocker],
) -> None:
    prefix, docker = installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    result = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert (result.state, result.image_id) == ("reused", IMAGE)
    assert docker.commands == []


@pytest.mark.parametrize("change", ["stamp", "context", "descriptor", "pruned", "replaced"])
def test_prepare_pinned_runtime_requires_reload_when_review_changes(
    installation: tuple[Path, LocalDocker], change: str
) -> None:
    prefix, docker = installation
    if change in {"pruned", "replaced"}:
        docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    if change == "stamp":
        with (prefix / "app" / "VERSION").open("a") as stamp:
            stamp.write("\n")
    elif change == "context":
        with (review.plan.runtime / "container" / "Dockerfile").open("a") as dockerfile:
            dockerfile.write("\n# stale closure\n")
    elif change == "descriptor":
        descriptor = review.plan.pins / "runtime.json"
        descriptor.write_text(
            descriptor.read_text().replace(docker.tag, "llm-recipes/stale:changed")
        )
    else:
        docker.target = None if change == "pruned" else OTHER_IMAGE

    result = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert result.state == "failed"
    assert "reload" in result.detail.lower()
    assert docker.commands == []


def test_reconcile_pinned_job_refuses_to_guess_outcome_when_waiter_evidence_is_missing(
    installation: tuple[Path, LocalDocker],
) -> None:
    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    def interrupted_wait(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        docker.wait(directory, name, command, record_process, guards, progress)
        (directory / f"{name}.exit").unlink()
        raise ValueError("Lost waiter evidence")

    result = pinned.prepare_pinned_runtime(review, wait=interrupted_wait, capture=docker.capture)
    docker.target = IMAGE

    assert result.state == "needs-recovery"
    with pytest.raises(ValueError, match=r"termination|evidence"):
        pinned.reconcile_pinned_job(prefix, result.identifier, capture=docker.capture)
    assert pinned.read_pinned_job(prefix, result.identifier).image_id is None


def test_check_pinned_device_starts_only_the_reviewed_immutable_image(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, docker = installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    monkeypatch.setattr(pinned, "gpu_groups", lambda: [42])

    assert pinned.check_pinned_device(review, capture=docker.capture) == 0

    assert docker.probe_config["Image"] == IMAGE
    host = docker.probe_config["HostConfig"]
    assert isinstance(host, dict)
    assert host["NetworkMode"] == "none"
    assert "Mounts" not in host
    assert "Binds" not in host
    assert host["GroupAdd"] == ["42"]
    assert docker.probe_requests == ["create", "json", "start", "wait", "remove"]
    assert not serving_creations(prefix)
    assert engine_observations(prefix, review.engine) == ((review.engine, review.daemon),)


@pytest.mark.parametrize("changed", ["not-reviewed", "pruned", "replaced"])
def test_check_pinned_device_refuses_to_start_without_fresh_immutable_image(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch, changed: str
) -> None:
    prefix, docker = installation
    docker.target = None if changed == "not-reviewed" else IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    docker.target = OTHER_IMAGE if changed == "replaced" else None
    monkeypatch.setattr(pinned, "gpu_groups", lambda: [42])

    with pytest.raises(ValueError, match=r"review|image"):
        pinned.check_pinned_device(review, capture=docker.capture)

    assert not docker.probe_requests


def test_check_pinned_device_reports_uncertainty_when_wait_cleanup_fails(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, docker = installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    docker.probe_failure = "wait-and-remove"
    monkeypatch.setattr(pinned, "gpu_groups", lambda: [42])

    with pytest.raises(ValueError, match=f"cleanup failed.*{'c' * 64}"):
        pinned.check_pinned_device(review, capture=docker.capture)

    assert docker.probe_requests == ["create", "json", "start", "wait", "remove"]
    assert len(serving_creations(prefix)) == 1


def test_cancel_pinned_job_waits_for_owned_client_before_reconciliation(
    installation: tuple[Path, LocalDocker],
) -> None:
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    client_running = Event()
    published: list[pinned.PinnedJob] = []

    def client(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        assert name == "build"
        return run_waited_command(
            directory,
            name,
            ("/bin/sh", "-c", "echo ready; exec sleep 15"),
            record_process,
            guards,
            progress,
        )

    with ThreadPoolExecutor() as pool:
        future = pool.submit(
            pinned.prepare_pinned_runtime,
            review,
            wait=client,
            capture=docker.capture,
            on_job=published.append,
            progress=lambda output: client_running.set() if "ready" in output else None,
        )
        assert client_running.wait(5)
        identifier = published[0].identifier
        with pytest.raises(lifecycle_locks.OperationBusy):
            pinned.reconcile_pinned_job(prefix, identifier, capture=docker.capture)
        pinned.cancel_pinned_job(prefix, identifier)
        assert future.result(timeout=5).state == "needs-recovery"

    with pytest.raises(ValueError, match="outcome not confirmed"):
        pinned.reconcile_pinned_job(prefix, identifier, capture=docker.capture)

    assert pinned.read_pinned_job(prefix, identifier).state == "needs-recovery"
    assert "ready" in pinned.read_pinned_log(prefix, identifier)


def test_reconcile_pinned_job_does_not_claim_a_visible_tag_after_interruption(
    installation: tuple[Path, LocalDocker],
) -> None:
    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    def interrupted_after_tag(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        result = docker.wait(directory, name, command, record_process, guards, progress)
        if name == "publish":
            raise ValueError("Interrupted after tag publication")
        return result

    job = pinned.prepare_pinned_runtime(review, wait=interrupted_after_tag, capture=docker.capture)
    assert job.state == "needs-recovery"
    docker.unavailable = True
    with pytest.raises(ValueError, match="inspection unavailable"):
        pinned.reconcile_pinned_job(prefix, job.identifier, capture=docker.capture)
    assert pinned.read_pinned_job(prefix, job.identifier) == job
    docker.unavailable = False
    with pytest.raises(ValueError, match="inspection unavailable"):
        pinned.reconcile_pinned_job(
            prefix,
            job.identifier,
            capture=lambda command: subprocess.CompletedProcess(
                command, 1, "", "No such image: unrelated:tag"
            ),
        )
    socket = Path(docker.endpoint.removeprefix("unix://"))
    socket.rename(socket.with_suffix(".other"))
    socket.symlink_to(socket.with_suffix(".other"))
    with pytest.raises(ValueError, match="redirected"):
        pinned.reconcile_pinned_job(prefix, job.identifier, capture=docker.capture)
    socket.unlink()
    socket.with_suffix(".other").rename(socket)
    shutil.rmtree(prefix / "app")

    result = pinned.reconcile_pinned_job(prefix, job.identifier, capture=docker.capture)

    assert result.state == "stopped"
    assert result.image_id is None
    assert f"observed {IMAGE}" in result.detail
    assert "No successful build or reuse was recorded" in result.detail


def test_list_pinned_jobs_reports_unknown_versions_without_hiding_valid_history(
    installation: tuple[Path, LocalDocker],
) -> None:
    from dataclasses import asdict
    from unittest.mock import Mock

    prefix, docker = installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    job = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)
    unknown_id = "0" * 32
    unknown = prefix / pinned.JOB_DIRECTORY / unknown_id
    unknown.mkdir()
    (unknown / "record.json").write_text(
        json.dumps({**asdict(job), "identifier": unknown_id, "schema": 2})
    )
    unreadable = Mock()

    records = pinned.list_pinned_jobs(prefix, on_unreadable=unreadable)

    assert records == (job,)
    unreadable.assert_called_once_with()
    with pytest.raises(ValueError, match="Unsupported pinned runtime job version"):
        pinned.read_pinned_job(prefix, unknown_id)


def test_check_pinned_device_keeps_uncertain_create_evidence_in_the_reviewed_prefix(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    import paths

    prefix, docker = installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    other = prefix / "other-prefix"
    monkeypatch.setattr(paths, "runtime_prefix", lambda: other)
    docker.probe_failure = "create"
    monkeypatch.setattr(pinned, "gpu_groups", lambda: [42])

    with pytest.raises(ValueError, match="HTTP 500"):
        pinned.check_pinned_device(review, capture=docker.capture)

    assert len(serving_creations(prefix)) == 1
    assert not serving_creations(other)
    assert docker.probe_requests == ["create"]


def test_prepare_pinned_runtime_refuses_a_conflicting_existing_tag(
    installation: tuple[Path, LocalDocker],
) -> None:
    prefix, docker = installation
    docker.target = IMAGE
    docker.fingerprint = "f" * 64
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    with pytest.raises(ValueError, match="provenance differs"):
        pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert review.decision.status == "conflict"
    assert docker.commands == []
    assert pinned.list_pinned_jobs(prefix) == ()


@pytest.fixture
def radiance_installation(installation: tuple[Path, LocalDocker]) -> tuple[Path, LocalDocker]:
    prefix, docker = installation
    runtime = prefix / "app" / "runtimes" / "radiance"
    shutil.copytree(ROOT / "runtimes" / "radiance", runtime)
    plan = build_runtime.plan_build(runtime, runtime)
    docker.tag = plan.image
    docker.fingerprint = plan.fingerprint
    return prefix, docker


def test_check_pinned_device_restricts_radiance_probe_to_the_selected_render_node(
    radiance_installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, docker = radiance_installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, "radiance", capture=docker.capture)
    device = RadianceDevice(Path("/dev/dri/renderD129"), "GPU-deadbeef", (42, 17))
    monkeypatch.setattr(pinned_device, "radiance_device", lambda: device)

    assert pinned.check_pinned_device(review, capture=docker.capture) == 0

    labels = docker.probe_config["Labels"]
    assert isinstance(labels, dict)
    assert labels[CREATION_LABEL]
    assert docker.probe_config == {
        "Image": IMAGE,
        "User": f"{os.getuid()}:{os.getgid()}",
        "Env": ["ROCR_VISIBLE_DEVICES=GPU-deadbeef"],
        "Labels": {CREATION_LABEL: labels[CREATION_LABEL]},
        "HostConfig": {
            "NetworkMode": "none",
            "Init": True,
            "GroupAdd": ["17", "42"],
            "Devices": [
                {"PathOnHost": path, "PathInContainer": path, "CgroupPermissions": "rwm"}
                for path in ("/dev/kfd", "/dev/dri/renderD129")
            ],
        },
    }
    assert docker.probe_requests == ["create", "json", "start", "wait", "remove"]


def test_check_pinned_device_refuses_container_creation_when_radiance_device_is_ambiguous(
    radiance_installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, docker = radiance_installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, "radiance", capture=docker.capture)

    def ambiguous() -> RadianceDevice:
        raise ValueError("Ambiguous render node")

    monkeypatch.setattr(pinned_device, "radiance_device", ambiguous)
    with pytest.raises(ValueError, match="Ambiguous render node"):
        pinned.check_pinned_device(review, capture=docker.capture)

    assert not docker.probe_requests
    assert not serving_creations(prefix)


def test_prepare_pinned_runtime_builds_radiance_without_a_device(
    radiance_installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    from unittest.mock import Mock

    prefix, docker = radiance_installation
    device = Mock(side_effect=AssertionError("Building must not require a GPU"))
    monkeypatch.setattr(build_runtime, "radiance_device", device)
    monkeypatch.setattr(pinned_device, "radiance_device", device)
    review = pinned.preview_pinned_runtime(prefix, "radiance", capture=docker.capture)

    job = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert (job.state, job.image_id) == ("built", IMAGE)
    device.assert_not_called()


def test_prepare_pinned_runtime_refuses_daemon_swap_after_final_inspection(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, docker = installation
    current = "test-daemon"
    monkeypatch.setattr(DockerEngine, "identity", lambda self: current)
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    def change_daemon() -> None:
        nonlocal current
        current = "replacement-daemon"
        docker.daemon = current

    docker.on_final_inspection = change_daemon

    result = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert result.state == "needs-recovery"
    assert "daemon changed" in result.detail.lower()
    assert docker.commands == ["build"]
    assert docker.target is None
    assert docker.temporary


def test_prepare_pinned_runtime_refuses_success_when_daemon_changes_after_publication(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, docker = installation
    current = "test-daemon"
    monkeypatch.setattr(DockerEngine, "identity", lambda self: current)
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    def wait(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        nonlocal current
        result = docker.wait(directory, name, command, record_process, guards, progress)
        if name == "publish":
            current = "replacement-daemon"
            docker.daemon = current
        return result

    result = pinned.prepare_pinned_runtime(review, wait=wait, capture=docker.capture)

    assert result.state == "needs-recovery"
    assert "daemon changed" in result.detail.lower()
    assert not (prefix / "builds").exists()
    assert docker.temporary


@pytest.mark.parametrize("stage", ["build", "publish"])
def test_prepare_pinned_runtime_preserves_staging_when_wait_is_uncertain(
    installation: tuple[Path, LocalDocker], stage: str
) -> None:
    prefix, docker = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    context: Path | None = None

    def wait(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        nonlocal context
        result = docker.wait(directory, name, command, record_process, guards, progress)
        if name == "build":
            context = Path(command[-1])
        if name == stage:
            raise ValueError("Cancellation not confirmed")
        return result

    job = pinned.prepare_pinned_runtime(review, wait=wait, capture=docker.capture)

    assert job.state == "needs-recovery"
    assert docker.temporary
    if stage == "build":
        assert context is not None
        assert context.is_dir()


def test_prepare_pinned_runtime_rejects_unsupported_socket_before_build_but_allows_reuse(
    installation: tuple[Path, LocalDocker],
) -> None:
    prefix, docker = installation
    Path(docker.endpoint.removeprefix("unix://")).unlink()
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)

    failure = pinned.prepare_pinned_runtime(review, wait=docker.wait, capture=docker.capture)

    assert failure.state == "failed"
    assert "without sudo" in failure.detail
    assert not (prefix / pinned.JOB_DIRECTORY / failure.identifier / "staging").exists()
    assert not docker.commands

    docker.target = IMAGE
    reuse = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    assert (
        pinned.prepare_pinned_runtime(reuse, wait=docker.wait, capture=docker.capture).state
        == "reused"
    )


@pytest.mark.parametrize("swap", ["before-worker", "after-worker-inspects-tag"])
def test_prepare_pinned_runtime_never_tags_replacement_daemon_at_worker_gate(
    installation: tuple[Path, LocalDocker], swap: str
) -> None:
    prefix, original = installation
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=original.capture)
    replacement = LocalDocker()
    replacement.endpoint = original.endpoint
    replacement.daemon = "replacement-daemon"
    replacement.tag = original.tag
    replacement.temporary["already-present"] = IMAGE
    socket_path = original.endpoint.removeprefix("unix://")

    with ExitStack() as running:

        def replace_daemon() -> None:
            Path(socket_path).unlink()
            running.enter_context(running_docker(socket_path, replacement))
            original.close_after_reply = True

        def wait(
            directory: Path,
            name: str,
            command: tuple[str, ...],
            record_process: pinned.RecordProcess,
            guards: tuple[int, ...],
            progress: pinned.Progress | None,
        ) -> tuple[int, int | None]:
            if name == "publish":
                if swap == "before-worker":
                    replace_daemon()
                else:
                    original.on_final_inspection = replace_daemon
            return original.wait(directory, name, command, record_process, guards, progress)

        job = pinned.prepare_pinned_runtime(review, wait=wait, capture=original.capture)

    assert job.state == "needs-recovery"
    log = pinned.read_pinned_log(prefix, job.identifier)
    expected = "daemon changed" if swap == "before-worker" else "refusing to reconnect"
    assert expected in log
    assert original.target is None
    assert replacement.target is None
    assert original.temporary
    original.target = IMAGE
    with pytest.raises(ValueError, match="publish outcome not confirmed"):
        pinned.reconcile_pinned_job(prefix, job.identifier, capture=original.capture)
    assert pinned.read_pinned_job(prefix, job.identifier).unresolved


def test_check_pinned_device_refuses_replaced_daemon_before_container_creation(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix, docker = installation
    docker.target = IMAGE
    review = pinned.preview_pinned_runtime(prefix, FAMILY, capture=docker.capture)
    monkeypatch.setattr(DockerEngine, "identity", lambda self: review.daemon)
    docker.daemon = "replacement-daemon"

    with pytest.raises(ValueError, match="daemon changed"):
        pinned.check_pinned_device(review, capture=docker.capture)

    assert not docker.probe_requests
    assert not serving_creations(prefix)


@pytest.fixture
def compound_recipes(
    installation: tuple[Path, LocalDocker], monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, LocalDocker, tuple[Recipe, Recipe]]:
    prefix, docker = installation
    runtime = prefix / "app/runtimes" / FAMILY
    recipes = []
    for name in ("first", "second"):
        directory = prefix / "source/recipes" / name
        (directory / "config").mkdir(parents=True)
        (directory / "config/models.lock.json").write_text('{"target":{}}')
        recipes.append(
            Recipe(
                name,
                directory,
                FAMILY,
                runtime,
                FAMILY,
                FAMILY,
                docker.tag,
                8000,
                8192,
                "off",
                "off",
            )
        )

    def inspect(selected: Recipe, root: Path) -> ReadinessReport:
        return ReadinessReport(
            selected.name,
            str(root),
            selected.runtime,
            selected.image,
            selected.context,
            selected.draft,
            selected.vision,
            "now",
            "now",
            (
                ReadinessFinding("image", "ready", docker.target)
                if docker.target
                else ReadinessFinding("image", "needs-preparation", "Missing"),
                ReadinessFinding("models", "ready", "Present")
                if docker.models_ready
                else ReadinessFinding("models", "needs-preparation", "Missing"),
            ),
        )

    monkeypatch.setattr(recipe_preparation, "inspect_recipe", inspect)
    monkeypatch.setattr(
        recipe_preparation,
        "_build_labels",
        lambda _: {
            build_runtime.BUILD_INPUTS_LABEL: docker.fingerprint,
            build_runtime.BUILD_TARGET_LABEL: docker.tag,
        },
    )
    monkeypatch.setattr(recipe_preparation, "_docker_image_id", lambda _: docker.target)
    monkeypatch.setattr(recipe_preparation, "strata_weight_sources", lambda *_args, **_kwargs: ())
    monkeypatch.setattr(
        recipe_preparation, "strata_command", lambda *_args, **_kwargs: ["/bin/true"]
    )
    monkeypatch.setattr(recipe_preparation, "confirm_container_stopped", lambda *_: None)
    monkeypatch.setattr(recipe_preparation, "_model_check", lambda *_: None)
    monkeypatch.setattr(pinned_docker, "capture_docker_command", docker.capture)
    monkeypatch.setattr(recipe_preparation, "run_waited_command", docker.wait)
    monkeypatch.setattr(build_runtime, "repository_revision", lambda _: {"source": "test"})
    return prefix, docker, (recipes[0], recipes[1])


def test_prepare_recipe_shares_one_published_image_between_two_approved_recipes(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix, docker, (first, second) = compound_recipes
    plans = [
        recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")
        for recipe in (first, second)
    ]

    built, _ = recipe_preparation.prepare_recipe(plans[0], prefix=prefix)
    monkeypatch.setattr(
        pinned_docker, "approved_docker", lambda *_: pytest.fail("Reuse opened a socket")
    )
    reused, _ = recipe_preparation.prepare_recipe(plans[1], prefix=prefix)

    assert built is not None
    assert reused is not None
    assert built.pinned_build is not None
    assert built.pinned_build.published_image == IMAGE
    assert reused.stages[0].reused_image == IMAGE
    assert [stage.name for stage in built.stages] == ["build", "models"]
    assert all(stage.verified for record in (built, reused) for stage in record.stages)
    assert docker.commands == ["build", "publish"]
    assert not docker.probe_requests
    assert docker.target == IMAGE
    assert not docker.temporary
    assert {job.identifier for _, job in iter_jobs(prefix)} == {built.identifier, reused.identifier}
    assert pinned.list_pinned_jobs(prefix) == ()


@pytest.mark.parametrize(
    "change", ["image-id", "missing-again", "wrong-pins", "model-lock", "daemon"]
)
def test_prepare_recipe_rejects_changes_outside_the_reviewed_missing_to_reuse_delta(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]], change: str
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")
    docker.target = IMAGE

    def change_tag(_directory: Path) -> None:
        docker.target = OTHER_IMAGE if change == "image-id" else None

    if change == "wrong-pins":
        with (recipe.runtime_directory / "container/Dockerfile").open("a") as stream:
            stream.write("\n# changed\n")
    elif change == "model-lock":
        (recipe.directory / "config/models.lock.json").write_text('{"target":{},"new":true}')
    elif change == "daemon":
        docker.daemon = "different-daemon"

    with pytest.raises(ValueError, match=r"plan changed|reviewed image|daemon changed"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix, started=change_tag)

    assert docker.commands == []
    assert pinned.list_pinned_jobs(prefix) == ()


@pytest.mark.parametrize("failure", ["execution", "preflight"])
def test_prepare_recipe_preserves_built_image_when_models_fail(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
    monkeypatch: pytest.MonkeyPatch,
    failure: str,
) -> None:
    prefix, docker, (recipe, _) = compound_recipes

    def models_command(*_args: object, **_kwargs: object) -> list[str]:
        if failure == "preflight":
            raise ValueError("Cannot prepare model directory")
        return ["/bin/false"]

    monkeypatch.setattr(recipe_preparation, "strata_command", models_command)
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")

    with pytest.raises((StageFailed, ValueError), match=r"models exited|prepare model directory"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix)

    [(directory, record)] = iter_jobs(prefix)
    assert record.state == "failed"
    assert [(stage.name, stage.state) for stage in record.stages] == [
        ("build", "completed"),
        ("models", "failed"),
    ]
    assert record.pinned_build is not None
    assert record.pinned_build.built_image == IMAGE
    assert record.pinned_build.published_image == IMAGE
    assert docker.target == IMAGE
    assert not (directory / "staging").exists()
    assert not docker.temporary


@pytest.mark.parametrize("changed", ["pruned", "different-id", "wrong-labels"])
def test_prepare_recipe_refuses_build_verification_when_declared_tag_changes_at_retirement(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
    changed: str,
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    docker.models_ready = True

    def change_declared_tag() -> None:
        if changed == "pruned":
            docker.target = None
        elif changed == "different-id":
            docker.target = OTHER_IMAGE
        else:
            docker.fingerprint = "f" * 64

    docker.on_retirement = change_declared_tag
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")
    assert [step.name for step in plan.stages] == ["build"]

    with pytest.raises(ValueError, match="Cannot verify runtime image"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix)

    [(directory, record)] = iter_jobs(prefix)
    assert record.state == "failed"
    assert not record.stages[0].verified
    assert not (prefix / "builds").exists()
    assert (directory / "staging/container").is_dir()
    assert not docker.temporary


def test_read_job_preserves_preparation_history_when_the_saved_socket_is_redirected(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")
    record, _ = recipe_preparation.prepare_recipe(plan, prefix=prefix)
    assert record is not None
    assert record.state == "completed"
    saved_socket = Path(docker.endpoint.removeprefix("unix://"))

    saved_socket.rename(saved_socket.with_name("replacement.sock"))
    saved_socket.symlink_to(saved_socket.with_name("replacement.sock"))

    [(directory, observed)] = iter_jobs(prefix)
    assert observed == record
    assert read_job(directory) == record
    require_no_interrupted_jobs(prefix, prefix / "unrelated-data")


def test_reconcile_job_uses_durable_observations_without_reopening_docker(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    prefix, _, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")

    def interrupt(*_args: object, **_kwargs: object) -> None:
        raise SystemExit("Lost frontend before verifying the completed image stage")

    monkeypatch.setattr(recipe_preparation, "verify_pinned_image", interrupt)
    with pytest.raises(SystemExit, match="Lost frontend"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix)
    [(directory, before)] = iter_jobs(prefix)
    assert before.pinned_build is not None
    assert before.pinned_build.built_image == before.pinned_build.published_image == IMAGE
    assert [read_worker_result(directory, stage) for stage in ("build", "publish")] == ["0", "0"]
    monkeypatch.setattr(
        preparation_recovery, "approved_docker", lambda *_: pytest.fail("Docker unavailable")
    )

    recovered = reconcile_job(prefix, directory.name)

    assert recovered.state == "failed"
    assert recovered.pinned_build == before.pinned_build
    assert [(stage.state, stage.verified) for stage in recovered.stages] == [
        ("failed", False),
        ("pending", False),
    ]


def _interrupt_compound_waiter(
    prefix: Path,
    docker: LocalDocker,
    recipe: Recipe,
    interrupted: str,
    monkeypatch: pytest.MonkeyPatch,
) -> Path:
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")

    def wait(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        result = docker.wait(directory, name, command, record_process, guards, progress)
        if name == interrupted:
            raise SystemExit("Frontend lost after waiter completion")
        return result

    monkeypatch.setattr(recipe_preparation, "run_waited_command", wait)
    with pytest.raises(SystemExit, match="Frontend lost"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix)
    [(directory, record)] = iter_jobs(prefix)
    assert record.state == "running"
    assert read_worker_result(directory, interrupted) == "0"
    assert record.pinned_build is not None
    assert record.pinned_build.built_image == (IMAGE if interrupted == "publish" else None)
    assert record.pinned_build.published_image is None
    return directory


@pytest.mark.parametrize("interrupted", ["build", "publish"])
def test_reconcile_job_records_stopped_execution_when_exact_waiter_evidence_matches_docker(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
    monkeypatch: pytest.MonkeyPatch,
    interrupted: str,
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    directory = _interrupt_compound_waiter(prefix, docker, recipe, interrupted, monkeypatch)
    before = read_job(directory)
    temporary = dict(docker.temporary)

    recovered = reconcile_job(prefix, directory.name)

    assert recovered == read_job(directory)
    assert recovered.state == "failed"
    assert [(stage.state, stage.verified) for stage in recovered.stages] == [
        ("failed", False),
        ("pending", False),
    ]
    assert recovered.pinned_build == before.pinned_build
    assert (directory / "staging/container").is_dir()
    assert not (prefix / "builds").exists()
    assert docker.temporary == temporary
    assert docker.target == (IMAGE if interrupted == "publish" else None)
    assert docker.commands == (["build", "publish"] if interrupted == "publish" else ["build"])


@pytest.mark.parametrize(
    ("interrupted", "changed"),
    [
        ("build", "missing-iid"),
        ("build", "wrong-iid"),
        ("build", "redirected-iid"),
        ("build", "missing-attempt-ref"),
        ("build", "wrong-labels"),
        ("build", "missing-waiter"),
        ("build", "nonzero-waiter"),
        ("build", "different-daemon"),
        ("publish", "missing-tag"),
        ("publish", "wrong-tag-id"),
        ("publish", "wrong-labels"),
        ("publish", "redirected-endpoint"),
    ],
)
def test_reconcile_job_blocks_when_waiter_or_recorded_docker_evidence_is_not_exact(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
    monkeypatch: pytest.MonkeyPatch,
    interrupted: str,
    changed: str,
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    directory = _interrupt_compound_waiter(prefix, docker, recipe, interrupted, monkeypatch)
    iidfile = directory / "staging/image-id"
    waiter = directory / f"{interrupted}.exit"
    if changed == "missing-iid":
        iidfile.unlink()
    elif changed == "wrong-iid":
        iidfile.write_text(OTHER_IMAGE)
    elif changed == "redirected-iid":
        iidfile.rename(iidfile.with_suffix(".other"))
        iidfile.symlink_to(iidfile.with_suffix(".other"))
    elif changed == "missing-attempt-ref":
        docker.temporary.clear()
    elif changed == "wrong-labels":
        docker.fingerprint = "f" * 64
    elif changed == "missing-waiter":
        waiter.unlink()
    elif changed == "nonzero-waiter":
        waiter.write_text("1\n")
    elif changed == "different-daemon":
        docker.daemon = "replacement-daemon"
    elif changed == "missing-tag":
        docker.target = None
    elif changed == "wrong-tag-id":
        docker.target = OTHER_IMAGE
    else:
        saved_socket = Path(docker.endpoint.removeprefix("unix://"))
        saved_socket.rename(saved_socket.with_name("replacement.sock"))
        saved_socket.symlink_to(saved_socket.with_name("replacement.sock"))
    temporary = dict(docker.temporary)

    with pytest.raises(ValueError, match=rf"Docker {interrupted} outcome|{interrupted} waiter"):
        reconcile_job(prefix, directory.name)

    record = read_job(directory)
    assert record.state == "needs-recovery"
    assert [(stage.state, stage.verified) for stage in record.stages] == [
        ("needs-recovery", False),
        ("pending", False),
    ]
    assert (directory / "staging/container").is_dir()
    assert docker.temporary == temporary


@pytest.mark.parametrize("conflict", [False, True])
def test_prepare_recipe_resolves_competitor_at_final_worker_gate(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]], conflict: bool
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")

    def compete() -> None:
        docker.target = OTHER_IMAGE
        if conflict:
            docker.fingerprint = "f" * 64

    docker.on_final_inspection = compete

    if conflict:
        with pytest.raises(ValueError, match="Cannot publish runtime image"):
            recipe_preparation.prepare_recipe(plan, prefix=prefix)
    else:
        recipe_preparation.prepare_recipe(plan, prefix=prefix)

    [(directory, record)] = iter_jobs(prefix)
    assert record.state == ("failed" if conflict else "completed")
    assert record.stages[0].reused_image == (None if conflict else OTHER_IMAGE)
    assert record.pinned_build is not None
    assert record.pinned_build.publish_worker is not None
    assert record.pinned_build.built_image == IMAGE
    assert record.pinned_build.published_image is None
    assert docker.commands == ["build", "publish"]
    assert docker.target == OTHER_IMAGE
    assert not docker.tag_requests
    assert (directory / "staging").exists() == conflict
    require_no_interrupted_jobs(prefix, prefix / "data")


@pytest.mark.parametrize("damage", [None, "receipt", "waiter", "missing"])
def test_reconcile_job_requires_exact_no_mutation_evidence_after_worker_gate_interruption(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
    monkeypatch: pytest.MonkeyPatch,
    damage: str | None,
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")
    docker.on_final_inspection = lambda: setattr(docker, "target", OTHER_IMAGE)

    def wait(
        directory: Path,
        name: str,
        command: tuple[str, ...],
        record_process: pinned.RecordProcess,
        guards: tuple[int, ...],
        progress: pinned.Progress | None,
    ) -> tuple[int, int | None]:
        result = docker.wait(directory, name, command, record_process, guards, progress)
        if name == "publish":
            raise SystemExit("Lost frontend")
        return result

    monkeypatch.setattr(recipe_preparation, "run_waited_command", wait)
    with pytest.raises(SystemExit, match="Lost frontend"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix)
    [(directory, _)] = iter_jobs(prefix)
    if damage == "receipt":
        receipt = directory / "publish-skipped.json"
        receipt.write_text(receipt.read_text().replace(IMAGE, OTHER_IMAGE))
    elif damage == "waiter":
        (directory / "publish.exit").write_text("1\n")
    elif damage == "missing":
        (directory / "publish-skipped.json").unlink()

    if damage:
        with pytest.raises(ValueError, match=r"publish|publication"):
            reconcile_job(prefix, directory.name)
        assert read_job(directory).state == "needs-recovery"
    else:
        assert reconcile_job(prefix, directory.name).state == "failed"
        require_no_interrupted_jobs(prefix, prefix / "data")
    assert not docker.tag_requests
    assert (directory / "staging/container").is_dir()


def test_prepare_recipe_retains_uncertainty_when_publication_acknowledgement_is_lost(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")
    docker.lose_tag_acknowledgement = True

    with pytest.raises(StageFailed):
        recipe_preparation.prepare_recipe(plan, prefix=prefix)

    [(directory, record)] = iter_jobs(prefix)
    assert docker.target == IMAGE
    assert record.state == "needs-recovery"
    assert not (directory / "publish-skipped.json").exists()
    with pytest.raises(ValueError, match="publish outcome"):
        reconcile_job(prefix, directory.name)


def test_prepare_recipe_records_contender_as_reuse_when_it_wins_during_build(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    docker.competing_image = True
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")

    record, _ = recipe_preparation.prepare_recipe(plan, prefix=prefix)

    assert record is not None
    assert record.stages[0].reused_image == OTHER_IMAGE
    assert record.pinned_build is not None
    assert record.pinned_build.built_image == IMAGE
    assert record.pinned_build.published_image is None
    assert record.pinned_build.publish_worker is None
    assert docker.target == OTHER_IMAGE
    assert docker.commands == ["build"]


@pytest.mark.parametrize("blocked", ["direct-access", "inspection"])
def test_prepare_recipe_refuses_new_docker_work_when_mutation_cannot_be_approved(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]], blocked: str
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")

    def block_before_build(_directory: Path) -> None:
        if blocked == "direct-access":
            Path(docker.endpoint.removeprefix("unix://")).unlink()
        else:
            docker.unavailable = True

    with pytest.raises(ValueError, match=r"without sudo|Cannot inspect Docker"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix, started=block_before_build)

    [(directory, record)] = iter_jobs(prefix)
    assert record.state == "failed"
    assert not (directory / "staging").exists()
    assert docker.target is None
    assert docker.commands == []


def test_prepare_recipe_keeps_replaced_temporary_ref_when_retirement_cannot_be_verified(
    compound_recipes: tuple[Path, LocalDocker, tuple[Recipe, Recipe]],
) -> None:
    prefix, docker, (recipe, _) = compound_recipes
    plan = recipe_preparation.plan_recipe_preparation(recipe, prefix / "data")

    def replace_temporary_ref() -> None:
        if docker.target == IMAGE:
            [reference] = docker.temporary
            docker.temporary[reference] = OTHER_IMAGE

    docker.on_final_inspection = replace_temporary_ref
    with pytest.raises(ValueError, match="temporary runtime image changed"):
        recipe_preparation.prepare_recipe(plan, prefix=prefix)

    [(directory, record)] = iter_jobs(prefix)
    assert record.pinned_build is not None
    assert record.pinned_build.published_image == IMAGE
    assert docker.target == IMAGE
    assert docker.temporary == {f"llm-recipes-build:{record.identifier}": OTHER_IMAGE}
    assert (directory / "staging/container").is_dir()

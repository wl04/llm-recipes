#!/usr/bin/env python3
"""Build a locked recipe runtime and optionally run its GPU smoke check."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import shutil
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal, Protocol

from baseline.host import repository_revision
from docker_endpoint import DockerEngine
from launcher import (
    Recipe,
    discover_recipes,
    file_sha256,
    gpu_access_args,
    gpu_groups,
    image_reference,
    runtime_settings,
)
from lifecycle_locks import build_guard, image_publication_guard, run_with_guard
from paths import runtime_prefix
from pinned_docker import TagOccupied
from private_records import replace_private_record
from radiance_gpu import radiance_device, radiance_gpu_args
from recipe_ids import canonical_recipe_id
from runtime_selection import runtime_identifier
from serving_engines import pending_device_probe
from serving_start import create_labeled_container

ROOT = Path(__file__).resolve().parents[1]
BUILD_INPUTS_LABEL = "io.llm-recipes.build-inputs"
BUILD_TARGET_LABEL = "io.llm-recipes.build-target"


@dataclass(frozen=True)
class ResolvedRuntime:
    """A runtime's declared build selection, independent of recipes and Docker."""

    family: str
    locator: str
    source: Path
    pins: Path
    adapter: str
    engine: str
    image: str

    @property
    def descriptor_path(self) -> Path:
        return self.pins / "runtime.json"

    @classmethod
    def from_recipe(cls, recipe: Recipe) -> ResolvedRuntime:
        """Keep the recipe's effective locator, not its selected image override."""
        runtime = resolve_runtime(recipe.runtime_source.parents[1], recipe.runtime)
        if (runtime.pins, runtime.adapter, runtime.engine) != (
            recipe.runtime_directory.absolute(),
            recipe.adapter,
            recipe.engine,
        ):
            raise ValueError("Runtime descriptor disagrees with the resolved recipe")
        return runtime


def resolve_runtime(snapshot: Path, locator: str) -> ResolvedRuntime:
    """Read one installed or tracked descriptor without consulting the recipe catalog."""
    locator = runtime_identifier(locator)
    runtimes = snapshot.expanduser().resolve() / "runtimes"
    family = locator.split("/", 1)[0]
    pins = runtimes / locator
    settings = runtime_settings(pins, bounded=True)
    return ResolvedRuntime(
        family,
        locator,
        runtimes / family,
        pins,
        settings["adapter"],
        settings["engine"],
        settings["image"],
    )


def build_command(
    context: Path,
    base: str,
    image: str | None,
    max_jobs: int,
    *,
    attempt_id: str | None = None,
    iidfile: Path | None = None,
    labels: Mapping[str, str] | None = None,
    platform: str | None = None,
) -> list[str]:
    """Construct Docker argv; an execution attempt refreshes opt-in APT layers."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]*@sha256:[0-9a-f]{64}", base):
        raise ValueError("base_image must be pinned by SHA-256")
    if max_jobs < 1:
        raise ValueError("--max-jobs must be positive")
    refresh = []
    if (
        attempt_id is not None
        and "ARG APT_REFRESH" in (context / "Dockerfile").read_text().splitlines()
    ):
        refresh = ["--build-arg", f"APT_REFRESH={attempt_id}"]
    return [
        "sudo",
        "docker",
        "build",
        *(["--iidfile", str(iidfile)] if iidfile is not None else []),
        *(
            argument
            for key, value in (labels or {}).items()
            for argument in ("--label", f"{key}={value}")
        ),
        *(["--platform", platform] if platform is not None else []),
        "--progress=plain",
        "--build-arg",
        f"BASE_IMAGE={base}",
        "--build-arg",
        f"MAX_JOBS={max_jobs}",
        *refresh,
        *(["--tag", image_reference(image)] if image is not None else []),
        str(context),
    ]


def image_check_command(image_id: str, groups: list[int]) -> list[str]:
    """Run the image's built-in GPU check without mounting model files."""
    return [
        "sudo",
        "docker",
        "run",
        "--rm",
        "--pull=never",
        *gpu_access_args(groups),
        image_reference(image_id),
    ]


def radiance_image_check_command(image_id: str, *, uid: int, gid: int) -> list[str]:
    """Build the offline probe command for one gfx1201 and an immutable image."""
    if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
        raise ValueError("Radiance image check requires an immutable image ID")
    return [
        "sudo",
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--init",
        "--user",
        f"{uid}:{gid}",
        *radiance_gpu_args(radiance_device()),
        image_id,
    ]


def run_radiance_image_check(image_id: str) -> int:
    """Bound the model-free probe on the host even if the in-image deadline stalls."""
    probe = radiance_image_check_command(image_id, uid=os.getuid(), gid=os.getgid())
    return run_bounded_image_check(
        probe, DockerEngine.current(interactive=True), probe_kind="radiance"
    )


def run_bounded_image_check(
    probe: list[str],
    engine: DockerEngine,
    *,
    prefix: Path | None = None,
    probe_kind: Literal["device", "radiance"] = "device",
) -> int:
    """Retain recovery evidence until the attached CLI probe has been removed."""
    prefix = (prefix or runtime_prefix()).expanduser().resolve()
    daemon = engine.identity()
    interruption: KeyboardInterrupt | OSError | subprocess.SubprocessError | None = None
    code = 1
    with pending_device_probe(prefix, engine, daemon) as operation:
        name = f"llm-recipes-{probe_kind}-check-{operation}"
        command = [*probe[:3], "--name", name, *probe[3:]]
        container = create_labeled_container(command, engine, daemon, operation)
        if engine.identity() != daemon:
            raise ValueError("Docker daemon changed before starting the probe")
        try:
            if engine.interactive:
                code = subprocess.run(
                    container.start_command(attached=True), check=False, timeout=65
                ).returncode
            else:
                code = subprocess.run(
                    container.start_command(attached=True),
                    check=False,
                    timeout=65,
                    stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                ).returncode
        except (KeyboardInterrupt, OSError, subprocess.SubprocessError) as error:
            interruption = error
        _remove_cli_probe(engine, daemon, container.identity, probe_kind)
    if interruption is not None:
        raise interruption
    return code


def _remove_cli_probe(engine: DockerEngine, daemon: str, identity: str, probe_kind: str) -> None:
    label = "Radiance" if probe_kind == "radiance" else "Image"
    try:
        if engine.identity() != daemon:
            raise ValueError("Docker daemon changed")
        result = subprocess.run(
            engine.argv("container", "rm", "--force", identity),
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if result.returncode and f"No such container: {identity}" not in result.stderr:
            result.check_returncode()
        if engine.identity() != daemon:
            raise ValueError("Docker daemon changed")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        raise ValueError(f"{label} probe cleanup failed; inspect container {identity}") from error


def comfyui_build_fingerprint(context: Path) -> str:
    """Fingerprint shared Docker inputs; the two generated locks are pinned separately."""
    fingerprint = hashlib.sha256()
    for name in (".dockerignore", "Dockerfile", "check_image.py", "fetch_sources.py"):
        fingerprint.update(name.encode() + b"\0" + bytes.fromhex(file_sha256(context / name)))
    return fingerprint.hexdigest()


def comfyui_dependency_lock(pins: Path, shared: Path, digest: str) -> Path:
    """Locate and verify the wheel lock before preparing a Docker context."""
    lock = pins / "requirements.lock"
    if pins != shared and not lock.exists() and not lock.is_symlink():
        lock = shared / lock.name
    if file_sha256(lock) != digest:
        raise ValueError(f"Digest mismatch for {lock}; use the selected requirements.lock")
    return lock


@dataclass(frozen=True)
class BuildInput:
    """A file or directory in the approved Docker context."""

    relative: str
    source: Path
    sha256: str
    mode: int
    directory: bool


@dataclass(frozen=True)
class FrozenBuildInput:
    """A context entry with its approved bytes; None denotes a directory."""

    relative: str
    mode: int
    contents: bytes | None

    @property
    def digest(self) -> str:
        return "" if self.contents is None else hashlib.sha256(self.contents).hexdigest()


@dataclass(frozen=True)
class BuildPlan:
    """Concrete runtime inputs approved for a build; planning has no side effects."""

    runtime: Path
    pins: Path
    image: str
    max_jobs: int
    descriptor: bytes
    versions: bytes
    inputs: tuple[BuildInput, ...]
    fingerprint: str


ImageCapture = Callable[[list[str]], subprocess.CompletedProcess[str]]
PinnedImageStatus = Literal[
    "available", "missing", "unverified", "conflict", "inspection-unavailable"
]


@dataclass(frozen=True)
class PinnedImageDecision:
    """An observation for review, not permission to publish or start a container."""

    status: PinnedImageStatus
    image_id: str | None
    detail: str


class PublicationConflict(ValueError):
    """The declared tag cannot be reused and no publication was attempted."""


class BuildRunner(Protocol):
    def __call__(self, command: list[str], *, pass_fds: tuple[int, ...]) -> int:
        """Run to completion, inheriting the guards for the lifetime of the child."""
        ...


class BuildFailed(subprocess.CalledProcessError):
    """The builder failed before image verification; retain its exit status."""


def _input_bytes(path: Path) -> bytes:
    if path.is_symlink() or path.absolute() != path.resolve():
        raise ValueError(f"Build input contains a symlink: {path}")
    if not stat.S_ISREG(path.stat().st_mode):
        raise ValueError(f"Build input is not a regular file: {path}")
    return path.read_bytes()


def _json_object(contents: bytes, name: str) -> dict[str, object]:
    try:
        value: object = json.loads(contents)
    except ValueError as error:
        raise ValueError(f"Invalid {name}: {error}") from error
    if not isinstance(value, dict):
        raise ValueError(f"Invalid {name}: expected a JSON object")
    return value


def _required_string(metadata: dict[str, object], key: str, name: str) -> str:
    value = metadata.get(key)
    if not isinstance(value, str) or not value:
        raise ValueError(f"Invalid {name}: {key} must be a nonempty string")
    return value


def _build_input(relative: str, path: Path) -> BuildInput:
    if path.is_symlink() or path.absolute() != path.resolve():
        raise ValueError(f"Build input contains a symlink: {path}")
    mode = path.stat().st_mode
    directory = stat.S_ISDIR(mode)
    digest = "" if directory else hashlib.sha256(_input_bytes(path)).hexdigest()
    return BuildInput(relative, path, digest, stat.S_IMODE(mode), directory)


def plan_build(
    runtime: Path, pins: Path, *, image: str | None = None, max_jobs: int = 4
) -> BuildPlan:
    """Resolve build inputs without rediscovering or changing the runtime selection."""
    runtime, pins = runtime.absolute(), pins.absolute()
    context = runtime / "container"
    descriptor = _input_bytes(pins / "runtime.json")
    metadata = _json_object(descriptor, "runtime descriptor")
    selected_image = _required_string(metadata, "image", "runtime descriptor")
    _required_string(metadata, "engine", "runtime descriptor")
    selected_image = image_reference(image if image is not None else selected_image)
    lock_path = pins / "container/versions.lock.json"
    versions = _input_bytes(lock_path)
    lock = _json_object(versions, "runtime lock")
    base_image = _required_string(lock, "base_image", "runtime lock")
    build_command(context, base_image, selected_image, max_jobs)
    sources: dict[str, Path] = {".": context}
    for path in sorted(context.rglob("*")):
        if "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        sources[path.relative_to(context).as_posix()] = path
    if "Dockerfile" not in sources:
        raise ValueError(f"Missing Dockerfile in {context}")
    sources["versions.lock.json"] = lock_path
    if runtime.name == "comfyui":
        if (
            lock.get("build_inputs_sha256")
            and not lock_path.with_name("requirements.lock").is_file()
        ):
            raise ValueError("The ComfyUI release is missing its requirements.lock")
        sources["requirements.lock"] = comfyui_dependency_lock(
            lock_path.parent, context, _required_string(lock, "requirements_sha256", "runtime lock")
        )
        if (expected := lock.get("build_inputs_sha256")) and comfyui_build_fingerprint(
            context
        ) != expected:
            raise ValueError("ComfyUI Docker build inputs differ from the selected lock")
    inputs = tuple(_build_input(name, path) for name, path in sorted(sources.items()))
    fingerprint = build_fingerprint(
        descriptor, versions, {i.relative: (i.sha256, i.mode, i.directory) for i in inputs}
    )
    return BuildPlan(
        runtime, pins, selected_image, max_jobs, descriptor, versions, inputs, fingerprint
    )


def build_fingerprint(
    descriptor: bytes, versions: bytes, inputs: dict[str, tuple[str, int, bool]]
) -> str:
    """Fingerprint the descriptor, version lock and mode-sensitive context."""
    return hashlib.sha256(
        json.dumps(
            {
                "descriptor": hashlib.sha256(descriptor).hexdigest(),
                "versions": hashlib.sha256(versions).hexdigest(),
                "inputs": inputs,
            },
            sort_keys=True,
        ).encode()
    ).hexdigest()


def verified_radiance_image(runtime: Path, pins: Path, engine: DockerEngine) -> str:
    """Resolve the exact managed build on the daemon that will run it."""
    plan = plan_build(runtime, pins)
    data = engine.observe("image", "inspect", "--format", "{{json .}}", plan.image)
    metadata = _json_object(data.encode(), "Docker image inspection")
    identity = metadata.get("Id")
    config = metadata.get("Config")
    labels = config.get("Labels") if isinstance(config, dict) else None
    if (
        not isinstance(identity, str)
        or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity)
        or classify_pinned_labels(identity, labels, lambda: plan).status != "available"
    ):
        raise ValueError(f"Radiance image {plan.image} lacks matching managed build provenance")
    return identity


def _verify_plan(plan: BuildPlan) -> None:
    try:
        current = plan_build(plan.runtime, plan.pins, image=plan.image, max_jobs=plan.max_jobs)
    except (OSError, ValueError, KeyError) as error:
        raise ValueError("Runtime build inputs changed; inspect a fresh build plan") from error
    if current != plan:
        raise ValueError("Runtime build inputs changed; inspect a fresh build plan")


def freeze_build_inputs(plan: BuildPlan) -> tuple[FrozenBuildInput, ...]:
    """Retain the exact reviewed bytes, refusing a change during capture."""
    inputs = []
    for item in plan.inputs:
        contents = None if item.directory else _input_bytes(item.source)
        frozen = FrozenBuildInput(item.relative, item.mode, contents)
        if frozen.digest != item.sha256:
            raise ValueError("Runtime build inputs changed while snapshotting")
        inputs.append(frozen)
    _verify_plan(plan)
    return tuple(inputs)


def write_build_context(inputs: tuple[FrozenBuildInput, ...], context: Path) -> None:
    """Materialize validated entries into a fresh Docker context."""
    context.mkdir()
    for item in inputs:
        destination = context / item.relative
        if item.contents is None:
            destination.mkdir(parents=True, exist_ok=True)
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(item.contents)
        destination.chmod(item.mode)
    for item in reversed(inputs):
        if item.contents is None:
            (context / item.relative).chmod(item.mode)


def _snapshot_context(plan: BuildPlan, context: Path) -> None:
    write_build_context(freeze_build_inputs(plan), context)


def run_guarded_build(command: list[str], *, pass_fds: tuple[int, ...]) -> int:
    """Keep the build lease alive across sudo's descriptor-closing boundary."""
    return run_with_guard(command, pass_fds=pass_fds)


def _capture_build(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=False, text=True, capture_output=True, timeout=15)


def _capture_pinned(command: list[str]) -> subprocess.CompletedProcess[str]:
    return _capture_build(["sudo", "-n", *command[1:]])


def _is_declared_tag(plan: BuildPlan) -> bool:
    metadata = _json_object(plan.descriptor, "runtime descriptor")
    repository_tag = plan.image.rsplit("/", 1)[-1]
    return (
        plan.image == metadata.get("image")
        and ":" in repository_tag
        and "@" not in plan.image
        and not plan.image.startswith("sha256:")
    )


def image_missing_error(reference: str, detail: str) -> bool:
    """Recognize only Docker absence errors naming this exact image reference."""
    return any(
        detail == f"{prefix}No such image: {reference}"
        for prefix in ("", "Error: ", "Error response from daemon: ")
    )


def inspect_pinned_image(
    plan: BuildPlan, *, reference: str | None = None, capture: ImageCapture | None = None
) -> PinnedImageDecision:
    """Inspect identity and managed labels together; only a missing declared tag is buildable."""
    image = plan.image if reference is None else image_reference(reference)
    capture = capture or _capture_pinned
    try:
        result = capture(["sudo", "docker", "image", "inspect", "--format", "{{json .}}", image])
        if result.returncode:
            detail = result.stderr.strip() or "Docker image inspection failed"
            if image_missing_error(image, detail):
                if image == plan.image and _is_declared_tag(plan):
                    return PinnedImageDecision("missing", None, detail)
                return PinnedImageDecision(
                    "conflict", None, f"Selected image {image} is missing and cannot be built"
                )
            return PinnedImageDecision("inspection-unavailable", None, detail)
        metadata = _json_object(result.stdout.encode(), "Docker image inspection")
        identity = metadata.get("Id")
        config = metadata.get("Config")
        if not isinstance(identity, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", identity):
            raise ValueError("Docker did not report a valid immutable image ID")
        if not isinstance(config, dict) or "Labels" not in config:
            raise ValueError("Docker did not report the image label configuration")
        labels = config["Labels"]
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        return PinnedImageDecision("inspection-unavailable", None, str(error))
    if re.fullmatch(r"sha256:[0-9a-f]{64}", image) and identity != image:
        return PinnedImageDecision("conflict", identity, "Docker reported a different image ID")
    return classify_pinned_labels(identity, labels, lambda: plan)


def classify_pinned_labels(
    identity: str,
    labels: object,
    build_plan: Callable[[], BuildPlan],
    *,
    require_target: bool = True,
) -> PinnedImageDecision:
    """Check managed claims without requiring local build inputs for an unmanaged image."""
    if labels is None:
        labels = {}
    if not isinstance(labels, dict):
        return PinnedImageDecision(
            "inspection-unavailable", None, "Docker reported invalid image labels"
        )
    if BUILD_INPUTS_LABEL not in labels and (
        not require_target or BUILD_TARGET_LABEL not in labels
    ):
        return PinnedImageDecision("unverified", identity, "Image has no managed build provenance")
    plan = build_plan()
    if labels.get(BUILD_INPUTS_LABEL) != plan.fingerprint:
        return PinnedImageDecision(
            "conflict",
            identity,
            "Image build provenance differs from the selected runtime inputs.",
        )
    if require_target and labels.get(BUILD_TARGET_LABEL) != plan.image:
        return PinnedImageDecision(
            "conflict",
            identity,
            "The managed image build target differs from the declared image tag.",
        )
    return PinnedImageDecision(
        "available",
        identity,
        "Image matches managed build inputs" + (" and target" if require_target else ""),
    )


def verify_pinned_image(
    plan: BuildPlan, reference: str, image_id: str, capture: ImageCapture
) -> None:
    """Require the reference to resolve to the exact immutable ID and managed labels."""
    decision = inspect_pinned_image(plan, reference=reference, capture=capture)
    if decision.status != "available" or decision.image_id != image_id:
        raise ValueError(
            f"Cannot verify runtime image {reference} at {image_id}: {decision.detail}"
        )


def _verify_image_tag(reference: str, image_id: str, capture: ImageCapture) -> None:
    inspection = capture(["sudo", "docker", "image", "inspect", "--format", "{{.Id}}", reference])
    inspection.check_returncode()
    if inspection.stdout.strip() != image_id:
        raise ValueError("Runtime image tag changed during the build")


def _tag_image(image_id: str, target: str, run: BuildRunner, descriptors: tuple[int, ...]) -> None:
    promotion = ["sudo", "docker", "image", "tag", image_id, target]
    returncode = run(promotion, pass_fds=descriptors)
    if returncode:
        raise subprocess.CalledProcessError(returncode, promotion)


def _remove_temporary_image(reference: str, capture: ImageCapture) -> None:
    capture(["sudo", "docker", "image", "rm", reference]).check_returncode()


def _write_build_receipt(
    plan: BuildPlan,
    prefix: Path,
    image_id: str,
    checkout: dict[str, object] | None,
    *,
    reused: bool = False,
) -> dict[str, object]:
    metadata = _json_object(plan.descriptor, "runtime descriptor")
    lock = _json_object(plan.versions, "runtime lock")
    result: dict[str, object] = {
        "image": plan.image,
        "image_id": image_id,
        "checkout": checkout,
        "engine": metadata["engine"],
        "engine_version": metadata.get("engine_version"),
        "engine_source_version": metadata.get("engine_source_version"),
        "runtime_lock_sha256": hashlib.sha256(plan.versions).hexdigest(),
        "build_inputs_sha256": plan.fingerprint,
        "base_image": lock["base_image"],
        "sources": lock.get("sources"),
    }
    receipt_dir = prefix / "builds" / hashlib.sha256(plan.image.encode()).hexdigest()
    if receipt_dir.resolve() != receipt_dir:
        raise ValueError("Redirected build receipt directory")
    receipt_dir.mkdir(parents=True, exist_ok=True)
    if receipt_dir.resolve() != receipt_dir:
        raise ValueError("Redirected build receipt directory")
    # A reuse observation must not replace a receipt from the actual build.
    suffix = "-reuse.json" if reused else ".json"
    name = f"{image_id.removeprefix('sha256:')}{suffix}"
    if reused:
        result["reused"] = True
    for directory in (receipt_dir, receipt_dir.parent, prefix):
        descriptor = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            if directory == receipt_dir:
                replace_private_record(
                    descriptor, name, (json.dumps(result, indent=2) + "\n").encode()
                )
            else:
                os.fsync(descriptor)
        finally:
            os.close(descriptor)
    return result


@dataclass(frozen=True)
class TrackedBuild:
    directory: Path
    preflight: Callable[[], None]
    verify_daemon: Callable[[], None]
    retire_temporary_image: Callable[[str, str], None]
    record_built_image: Callable[[str], None] | None = None
    record_published_image: Callable[[str], None] | None = None


def temporary_build_tag(attempt_id: str) -> str:
    return f"llm-recipes-build:{attempt_id}"


def _build_temporary_image(
    plan: BuildPlan, run: BuildRunner, descriptors: tuple[int, ...], tracked: TrackedBuild | None
) -> tuple[str, str]:
    attempt_id = uuid.uuid4().hex if tracked is None else tracked.directory.name
    temporary_image = temporary_build_tag(attempt_id)
    staging = (
        tempfile.TemporaryDirectory(prefix="llm-recipes-build-")
        if tracked is None
        else nullcontext(str(tracked.directory / "staging"))
    )
    with staging as temporary:
        if tracked is not None:
            Path(temporary).mkdir(mode=0o700)
        context = Path(temporary) / "container"
        _snapshot_context(plan, context)
        iidfile = Path(temporary) / "image-id"
        lock = _json_object(plan.versions, "runtime lock")
        command = build_command(
            context,
            _required_string(lock, "base_image", "runtime lock"),
            temporary_image,
            plan.max_jobs,
            attempt_id=attempt_id,
            iidfile=iidfile,
            labels={BUILD_INPUTS_LABEL: plan.fingerprint, BUILD_TARGET_LABEL: plan.image},
        )
        returncode = run(command, pass_fds=descriptors)
        if returncode:
            raise BuildFailed(returncode, command)
        image_id = iidfile.read_text().strip()
        if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
            raise ValueError("Build did not record a valid immutable image ID")
    return temporary_image, image_id


def execute_build(
    plan: BuildPlan,
    *,
    missing_only: bool = False,
    run: BuildRunner | None = None,
    capture: ImageCapture | None = None,
    prefix: Path | None = None,
    revision: dict[str, object] | None = None,
    reviewed_image: PinnedImageDecision | None = None,
    verify_installation: Callable[[], None] | None = None,
    tracked: TrackedBuild | None = None,
) -> dict[str, object]:
    """Publish a verified build and report whether a missing-only build reused the tag.

    Missing-only callers must exclude Docker writers outside this account's managed builds.
    A reviewed reuse cannot switch IDs or become a build. Installation checks run under the
    publication guards before execution and, for a new build, before publication.
    A tracked attempt retains staging on an uncertain exit. Its directory name identifies
    its temporary image tag.
    """
    prefix = (prefix or runtime_prefix()).expanduser().resolve()
    run = run or run_guarded_build
    capture = capture or (_capture_pinned if missing_only else _capture_build)
    if tracked is not None and not missing_only:
        raise ValueError("Tracked publication requires a missing-only build")
    if missing_only and not _is_declared_tag(plan):
        raise ValueError("Missing-only publication requires the descriptor's image tag")
    if reviewed_image is not None and (
        not missing_only or reviewed_image.status not in {"missing", "available"}
    ):
        raise ValueError("A pinned review must approve a build or reuse")
    with (
        build_guard(prefix, plan.image) as installation,
        image_publication_guard(plan.image) as tag,
    ):
        descriptors = (*installation, tag)
        _verify_plan(plan)
        if verify_installation is not None:
            verify_installation()
        if missing_only:
            decision = inspect_pinned_image(plan, capture=capture)
            if (
                reviewed_image is not None
                and reviewed_image.status == "available"
                and (decision.status, decision.image_id) != ("available", reviewed_image.image_id)
            ):
                raise ValueError("The reviewed image is no longer at the declared tag")
            if decision.status == "available" and decision.image_id is not None:
                if tracked is not None:
                    tracked.verify_daemon()
                return _write_build_receipt(plan, prefix, decision.image_id, None, reused=True)
            if decision.status != "missing":
                raise ValueError(f"Cannot prepare runtime image {plan.image}: {decision.detail}")
        if tracked is not None:
            tracked.preflight()
        checkout = revision if revision is not None else repository_revision(ROOT)
        temporary_image, image_id = _build_temporary_image(plan, run, descriptors, tracked)
        built_image_id = image_id
        if not missing_only:
            _verify_plan(plan)
            _verify_image_tag(temporary_image, image_id, capture)
            _tag_image(image_id, plan.image, run, descriptors)
            _verify_image_tag(plan.image, image_id, capture)
            _remove_temporary_image(temporary_image, capture)
            return _write_build_receipt(plan, prefix, image_id, checkout)

        verify_pinned_image(plan, temporary_image, image_id, capture)
        if tracked is not None:
            tracked.verify_daemon()
            if tracked.record_built_image is not None:
                tracked.record_built_image(image_id)
        try:
            _verify_plan(plan)
            if verify_installation is not None:
                verify_installation()
            decision = inspect_pinned_image(plan, capture=capture)
            reused = decision.status != "missing"
            if decision.status == "missing":
                if tracked is not None:
                    tracked.verify_daemon()
                try:
                    _tag_image(image_id, plan.image, run, descriptors)
                except TagOccupied:
                    if tracked is None:
                        raise
                    _verify_plan(plan)
                    if verify_installation is not None:
                        verify_installation()
                    decision = inspect_pinned_image(plan, capture=capture)
                    tracked.verify_daemon()
                    reused = True
            if reused:
                if decision.status != "available" or decision.image_id is None:
                    raise PublicationConflict(
                        f"Cannot publish runtime image {plan.image}: {decision.detail}"
                    )
                image_id = decision.image_id
                checkout = None
        except BaseException as error:
            if tracked is not None:
                error.add_note(f"Temporary image reference retained: {temporary_image}")
                raise
            try:
                _remove_temporary_image(temporary_image, capture)
            except (OSError, subprocess.SubprocessError) as cleanup_error:
                error.add_note(f"Cannot remove temporary image {temporary_image}: {cleanup_error}")
            raise
        if tracked is None:
            _remove_temporary_image(temporary_image, capture)
        verify_pinned_image(plan, plan.image, image_id, capture)
        if tracked is not None:
            tracked.verify_daemon()
            if not reused and tracked.record_published_image is not None:
                tracked.record_published_image(image_id)
            tracked.retire_temporary_image(temporary_image, built_image_id)
            tracked.verify_daemon()
            verify_pinned_image(plan, plan.image, image_id, capture)
            try:
                shutil.rmtree(tracked.directory / "staging")
            except OSError as error:
                raise ValueError("Cannot retire completed pinned build staging") from error
        result = _write_build_receipt(plan, prefix, image_id, checkout, reused=reused)
        return {**result, "reused": reused}


def main(argv: list[str] | None = None) -> int:
    """Build the image selected by a runtime descriptor or a local candidate tag."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "runtime",
        choices=sorted(
            p.name for p in (ROOT / "runtimes").iterdir() if (p / "runtime.json").is_file()
        ),
    )
    selection = parser.add_mutually_exclusive_group()
    selection.add_argument("--recipe", help="Build the image selected by this recipe")
    selection.add_argument("--version", help="Build the selected runtime release lock")
    parser.add_argument("--tag", help="Override the image tag, for example v0.2.16-rocm10.2")
    parser.add_argument("--max-jobs", type=int, default=4)
    parser.add_argument(
        "--check", action="store_true", help="Check image and GPU startup without loading a model"
    )
    args = parser.parse_args(argv)
    runtime = ROOT / "runtimes" / args.runtime
    pins = runtime
    if args.version:
        if not re.fullmatch(r"v[0-9][A-Za-z0-9.-]*", args.version):
            parser.error("--version requires a release identifier")
        pins = runtime / "releases" / args.version
    try:
        if args.recipe:
            recipe_id = canonical_recipe_id(args.recipe)
            recipe = discover_recipes(ROOT / "recipes", name=recipe_id, local=False)[recipe_id]
            if recipe.runtime_source != runtime:
                parser.error("--recipe must select the requested runtime")
            pins = recipe.runtime_directory
        plan = plan_build(runtime, pins, max_jobs=args.max_jobs)
        image = plan.image
        if args.tag is not None:
            if not re.fullmatch(r"[\w][\w.-]{0,127}", args.tag, re.ASCII):
                raise ValueError("invalid Docker tag")
            if "@" in image:
                raise ValueError("a digest-pinned runtime image cannot be retagged with --tag")
            image = re.sub(r":[^/:]+$", "", image) + ":" + args.tag
        result = execute_build(replace(plan, image=image))
        image_id = str(result["image_id"])
        print(json.dumps(result, indent=2), flush=True)
        if args.check:
            if runtime.name == "radiance":
                return run_radiance_image_check(image_id)
            return subprocess.run(
                image_check_command(image_id, gpu_groups()),
                check=False,
            ).returncode
    except BuildFailed as error:
        return error.returncode
    except (KeyError, OSError, ValueError, subprocess.SubprocessError) as error:
        parser.exit(1, f"build_runtime: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""Build a locked recipe runtime and optionally run its GPU smoke check."""

import argparse
import hashlib
import json
import os
import re
import stat
import subprocess
import tempfile
import uuid
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Protocol

from baseline.host import repository_revision
from docker_endpoint import DockerEngine
from launcher import discover_recipes, file_sha256, gpu_access_args, gpu_groups, image_reference
from lifecycle_locks import build_guard, run_with_guard
from paths import runtime_prefix
from radiance_gpu import radiance_device, radiance_gpu_args
from recipe_ids import canonical_recipe_id
from serving_start import create_serving_container

ROOT = Path(__file__).resolve().parents[1]


def build_command(
    context: Path, base: str, image: str | None, max_jobs: int, *, attempt_id: str | None = None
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
    name = f"llm-recipes-radiance-check-{uuid.uuid4().hex}"
    engine = DockerEngine.current(interactive=True)
    probe[3:3] = ["--name", name]
    container = create_serving_container(probe, engine)
    command = container.start_command(attached=True)
    try:
        return subprocess.run(command, check=False, timeout=65).returncode
    except (KeyboardInterrupt, subprocess.TimeoutExpired) as error:
        cleanup_engine = DockerEngine(engine.endpoint, interactive=False)
        cleanup = subprocess.run(
            cleanup_engine.argv("container", "rm", "--force", container.identity),
            check=False,
            capture_output=True,
            text=True,
            timeout=15,
        )
        if cleanup.returncode and f"No such container: {container.identity}" not in cleanup.stderr:
            raise ValueError(
                f"Radiance probe cleanup failed; inspect container {container.identity}"
            ) from error
        raise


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
        or not isinstance(labels, dict)
        or labels.get("io.llm-recipes.build-inputs") != plan.fingerprint
        or labels.get("io.llm-recipes.build-target") != plan.image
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


def _verify_image_tag(
    reference: str,
    image_id: str,
    capture: Callable[[list[str]], subprocess.CompletedProcess[str]],
) -> None:
    inspection = capture(["sudo", "docker", "image", "inspect", "--format", "{{.Id}}", reference])
    inspection.check_returncode()
    if inspection.stdout.strip() != image_id:
        raise ValueError("Runtime image tag changed during the build")


def execute_build(
    plan: BuildPlan,
    *,
    run: BuildRunner | None = None,
    capture: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    prefix: Path | None = None,
    revision: dict[str, object] | None = None,
) -> dict[str, object]:
    """Build an isolated input snapshot and persist verified immutable image provenance."""
    prefix = (prefix or runtime_prefix()).expanduser().resolve()
    run = run or run_guarded_build
    capture = capture or _capture_build
    with build_guard(prefix, plan.image) as descriptors:
        _verify_plan(plan)
        checkout = revision if revision is not None else repository_revision(ROOT)
        attempt_id = uuid.uuid4().hex
        temporary_image = f"llm-recipes-build:{attempt_id}"
        with tempfile.TemporaryDirectory(prefix="llm-recipes-build-") as temporary:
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
            )
            command[3:3] = [
                "--iidfile",
                str(iidfile),
                "--label",
                f"io.llm-recipes.build-inputs={plan.fingerprint}",
                "--label",
                f"io.llm-recipes.build-target={plan.image}",
            ]
            returncode = run(command, pass_fds=descriptors)
            if returncode:
                raise BuildFailed(returncode, command)
            image_id = iidfile.read_text().strip()
            if not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id):
                raise ValueError("Build did not record a valid immutable image ID")
        _verify_plan(plan)
        _verify_image_tag(temporary_image, image_id, capture)
        promotion = ["sudo", "docker", "image", "tag", image_id, plan.image]
        returncode = run(promotion, pass_fds=descriptors)
        if returncode:
            raise subprocess.CalledProcessError(returncode, promotion)
        _verify_image_tag(plan.image, image_id, capture)
        cleanup = capture(["sudo", "docker", "image", "rm", temporary_image])
        cleanup.check_returncode()
        metadata = _json_object(plan.descriptor, "runtime descriptor")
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
        if receipt_dir.resolve() != receipt_dir.absolute():
            raise ValueError("Redirected build receipt directory")
        receipt_dir.mkdir(parents=True, exist_ok=True)
        if receipt_dir.resolve() != receipt_dir.absolute():
            raise ValueError("Redirected build receipt directory")
        receipt = receipt_dir / f"{image_id.removeprefix('sha256:')}.json"
        # A private temporary file avoids following pre-existing receipt symlinks.
        with tempfile.NamedTemporaryFile(mode="w", dir=receipt_dir, delete=False) as output:
            try:
                json.dump(result, output, indent=2)
                output.write("\n")
                output.flush()
                os.fsync(output.fileno())
                os.replace(output.name, receipt)
            finally:
                Path(output.name).unlink(missing_ok=True)
        return result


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
            recipe = discover_recipes(ROOT / "recipes", local=False)[recipe_id]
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

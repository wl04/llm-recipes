"""Verify a pinned ComfyUI candidate using an isolated, persistent data directory."""

import hashlib
import json
import socket
import sys
import tempfile
import zlib
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from http.client import HTTPException
from pathlib import Path
from urllib.parse import quote, urlencode
from urllib.request import Request
from uuid import uuid4

from baseline.lifecycle import (
    GPU_IN_USE_GIB,
    ContainerControl,
    LifecycleError,
    maintain_sudo_ticket,
)
from baseline.sources import read_gpu
from check_comfyui import (
    check_generation,
    check_service,
    load_checkpoint,
    local_urlopen,
    read_object,
)
from command_hints import command_hint
from host_facts import GFX_ARCH_BY_DEVICE, GIB, amd_devices
from launcher import (
    Recipe,
    file_sha256,
    record_start_facts,
    resolve_launch_options,
    select_image,
    write_json_atomic,
)
from model_artifacts import artifact_path
from preparation_commands import PreparationTarget, comfyui_command
from prepare_comfyui_models import (
    require_checkpoint_verification_record,
    verify_checkpoint_for_use,
)
from runtime_selection import recipe_inputs, runtime_inputs
from trial_process import StoppedTrialFailure, TrialPreflightRefusal

STARTUP_TIMEOUT = 180.0
GENERATION_TIMEOUT = 300.0
PERSISTENCE_TIMEOUT = 15.0
WORKFLOW_ROUTE = "/userdata/" + quote("workflows/upgrade-smoke.json", safe="")


def checked_checkpoint(recipe: Recipe, models: Path) -> Path:
    checkpoint = load_checkpoint(recipe)
    try:
        target = checkpoint.path(models)
        verify_checkpoint_for_use(checkpoint, target)
    except (OSError, ValueError) as error:
        preparation = PreparationTarget(
            recipe.directory,
            recipe.runtime_source,
            models,
            recipe.runtime_source.parents[1] / "scripts",
            recipe.image,
        )
        raise ValueError(
            command_hint(
                f"{recipe.name}: {error}\nPrepare the pinned checkpoint explicitly",
                comfyui_command(preparation, smoke=True),
                stream=sys.stderr,
            )
        ) from error
    return target


def fingerprint(recipe: Recipe, models: Path, *, checkpoint_prefix: Path | None = None) -> str:
    """Bind acceptance to the checkpoint and smoke inputs, optionally without hashing weights."""
    pin = load_checkpoint(recipe)
    if checkpoint_prefix is None:
        checkpoint = checked_checkpoint(recipe, models)
    else:
        checkpoint = pin.path(models)
        require_checkpoint_verification_record(pin, checkpoint, checkpoint_prefix)
    source = recipe.runtime_source
    scripts = source.parents[1] / "scripts"
    inputs: tuple[Path, ...] = (
        recipe.directory / "config/launch.json",
        recipe.directory / "config/models.lock.json",
        recipe.runtime_directory / "runtime.json",
        recipe.runtime_directory / "container/versions.lock.json",
        recipe.runtime_directory / "container/requirements.lock",
        source / "scripts/serve.py",
        source / "workflows/smoke.json",
        scripts / "check_comfyui.py",
        scripts / "comfyui_smoke.py",
        scripts / "launcher.py",
        Path(__file__).with_name("docker_endpoint.py"),
        Path(__file__).with_name("serving_start.py"),
        Path(__file__).with_name("serving_engines.py"),
        Path(__file__).with_name("launcher.py"),
        Path(__file__).with_name("baseline") / "lifecycle.py",
        scripts / "baseline/lifecycle.py",
        scripts / "container_process.py",
        Path(__file__),
        Path(__file__).with_name("check_comfyui.py"),
    )
    helpers = (
        scripts / "prepare_comfyui_models.py",
        Path(__file__).with_name("prepare_comfyui_models.py"),
    )
    inputs += tuple(path for path in helpers if path.is_file())
    facts = [
        str(checkpoint),
        pin.sha256,
        recipe_inputs(recipe.directory),
        runtime_inputs(recipe.runtime_directory, recipe.runtime_source),
        *(file_sha256(path) for path in inputs),
    ]
    return hashlib.sha256(json.dumps(facts).encode()).hexdigest()


def gpu_vram_gib(arch: str, pci_root: Path = Path("/sys/bus/pci/devices")) -> float:
    """Measure VRAM use on the single AMD device matching the locked gfx architecture."""
    devices = [
        pci_root / name
        for _, name in amd_devices(pci_root)
        if GFX_ARCH_BY_DEVICE.get((pci_root / name / "device").read_text().strip()) == arch
    ]
    if len(devices) != 1:
        raise ValueError(f"Expected one AMD PCI device with architecture {arch}, found {devices}")
    used = read_gpu(devices[0]).values.get("vram_bytes")
    if used is None:
        raise ValueError(f"Cannot read VRAM use for {devices[0].name}")
    return used / GIB


def check_gpu_idle(arch: str) -> None:
    used = gpu_vram_gib(arch)
    if used > GPU_IN_USE_GIB:
        raise ValueError(f"{arch} holds {used:.1f} GiB; stop its workloads before verification")


_SMOKE_ERRORS = (
    LifecycleError,
    HTTPException,
    ValueError,
    OSError,
    KeyError,
    TypeError,
    AttributeError,
    zlib.error,
)


@contextmanager
def running(recipe: Recipe, image_id: str, models: Path, data: Path, logs: Path) -> Iterator[str]:
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    options = resolve_launch_options(
        recipe,
        name=f"comfyui-smoke-{uuid4().hex[:12]}",
        models=models,
        logs=logs,
        port=port,
        detached=True,
    )
    options = replace(options, comfyui_trial_data=data)
    selected = select_image(recipe, image_id)
    lock = read_object(recipe.runtime_directory / "container/versions.lock.json")
    control = ContainerControl(
        selected,
        options,
        repo_scripts=recipe.runtime_source.parents[1] / "scripts",
        gpu_vram_gib=lambda: gpu_vram_gib(lock["gpu_arch"]),
        record_facts=lambda info, engine: record_start_facts(
            selected,
            options,
            container_id=info.container_id,
            image_id=info.image_id,
            engine=engine,
        ),
    )
    try:
        control.preflight()
    except (LifecycleError, OSError, ValueError) as error:
        raise TrialPreflightRefusal(str(error)) from error
    failure = None
    try:
        started = control.start()
        try:
            if started.meta.get("image_id") != image_id:
                raise ValueError("The ComfyUI server started from a different image")
            yield f"http://127.0.0.1:{port}"
        except _SMOKE_ERRORS as error:
            failure = error
    finally:
        control.stop()
    if failure is not None:
        raise StoppedTrialFailure(str(failure)) from failure


def persist(base: str, image: bytes) -> tuple[str, bytes]:
    boundary = uuid4().hex
    name = "upgrade-smoke.png"
    form = (
        (
            f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="{name}"\r\n'
            "Content-Type: image/png\r\n\r\n"
        ).encode()
        + image
        + f"\r\n--{boundary}--\r\n".encode()
    )
    upload = Request(
        base + "/upload/image",
        data=form,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
    )
    with local_urlopen(upload, timeout=PERSISTENCE_TIMEOUT) as response:
        try:
            receipt = json.load(response)
        except ValueError as error:
            raise ValueError("Invalid ComfyUI input upload response") from error
    if receipt.get("name") != name or receipt.get("type") != "input" or receipt.get("subfolder"):
        raise ValueError(f"Unexpected input upload response: {receipt}")
    workflow = json.dumps(
        {"version": 0.4, "last_node_id": 0, "last_link_id": 0, "nodes": [], "links": []}
    ).encode()
    save = Request(
        base + WORKFLOW_ROUTE, data=workflow, headers={"Content-Type": "application/json"}
    )
    with local_urlopen(save, timeout=PERSISTENCE_TIMEOUT) as response:
        if not 200 <= response.status < 300:
            raise ValueError("Cannot save the ComfyUI smoke workflow")
    return name, workflow


def verify_persisted(base: str, route: str, expected: bytes) -> None:
    with local_urlopen(base + route, timeout=PERSISTENCE_TIMEOUT) as response:
        if response.read(len(expected) + 1) != expected:
            raise ValueError(f"ComfyUI did not retain {route} after recreation")


def view_route(filename: str, subfolder: str, kind: str) -> str:
    return "/view?" + urlencode({"filename": filename, "subfolder": subfolder, "type": kind})


def run(
    recipe: Recipe,
    models: Path,
    image_id: str,
    key: str,
    *,
    inputs_sha256: str,
) -> Path:
    """Generate cold and warm, then verify files through a second owned container."""
    checked_checkpoint(recipe, models)
    parent = artifact_path(models, f"comfyui-trials/{key}/{recipe.name}")
    parent.mkdir(parents=True, exist_ok=True)
    attempt = Path(tempfile.mkdtemp(prefix="attempt-", dir=parent))
    data = attempt / "data"
    recipe_data = data / recipe.data_subpath
    logs = attempt / "logs"
    lock = read_object(recipe.runtime_directory / "container/versions.lock.json")
    output = recipe_data / "output"
    try:
        with maintain_sudo_ticket(lambda message: print(message, file=sys.stderr)):
            with running(recipe, image_id, models, data, logs / "initial") as base:
                stats = check_service(base, lock, STARTUP_TIMEOUT)
                jobs = check_generation(recipe, base, models, recipe_data, GENERATION_TIMEOUT)
                original = {job.path: job.path.read_bytes() for job in jobs}
                uploaded, workflow = persist(base, original[jobs[0].path])
            with running(recipe, image_id, models, data, logs / "recreated") as base:
                check_service(base, lock, STARTUP_TIMEOUT)
                verify_persisted(base, WORKFLOW_ROUTE, workflow)
                verify_persisted(base, view_route(uploaded, "", "input"), original[jobs[0].path])
                for path, png in original.items():
                    folder = path.parent.relative_to(output).as_posix().removeprefix(".")
                    verify_persisted(base, view_route(path.name, folder, "output"), png)
    except (StoppedTrialFailure, TrialPreflightRefusal) as error:
        raise type(error)(f"{recipe.name}: {error}. Trial data and logs: {attempt}") from error
    except _SMOKE_ERRORS as error:
        raise ValueError(f"{recipe.name}: {error}. Trial data and logs: {attempt}") from error
    receipt = attempt / "acceptance.json"
    write_json_atomic(
        receipt,
        {
            "image_id": image_id,
            "inputs_sha256": inputs_sha256,
            "system_stats": stats,
            "jobs": [
                {"path": str(job.path), "job": job.job, "seconds": job.seconds, "seed": job.seed}
                for job in jobs
            ],
            "recreation_verified": True,
            "logs": str(logs),
        },
    )
    return receipt

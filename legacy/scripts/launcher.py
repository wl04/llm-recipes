"""Recipe discovery, launch plans, and process operations shared by CLI interfaces."""

import hashlib
import json
import os
import re
import subprocess
import sys
import threading
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path

import host_facts
import paths
import pi_config
from docker_endpoint import DockerEngine
from lifecycle_locks import OperationBusy, data_guard, file_guard
from local_artifacts import reserve_output
from model_artifacts import artifact_path
from prepare_comfyui_models import serving_checkpoints, verify_checkpoint_for_use
from private_records import read_bounded_record
from radiance_gpu import RadianceDevice, radiance_gpu_args
from radiance_settings import MAX_RADIANCE_CONTEXT, render_radiance_settings
from runtime_selection import (
    RuntimePin,
    SelectionStack,
    installed_registry,
    read_selection,
    recipe_inputs,
    runtime_inputs,
)
from runtime_selection import (
    runtime_identifier as runtime_identifier,
)
from serving_start import create_serving_container


@dataclass(frozen=True)
class Recipe:
    """A launchable recipe, independent of running instances."""

    name: str
    directory: Path
    runtime: str
    runtime_directory: Path
    adapter: str
    engine: str
    image: str
    port: int
    context: int
    draft: str
    vision: str
    engine_version: str | None = None
    engine_source_version: str | None = None
    selection: SelectionStack | None = None
    image_override: str | None = None

    @property
    def runtime_source(self) -> Path:
        return self.runtime_directory.parents[1] if "/" in self.runtime else self.runtime_directory

    @property
    def container_scripts(self) -> Path:
        return self.runtime_source.parents[1] / "scripts"

    @property
    def data_subpath(self) -> Path:
        """Data folder of this recipe under the models root; mirrors recipes/."""
        return paths.RECIPES_SUBPATH / self.name

    def gpu_architecture(self) -> str:
        """Architecture required by the selected image's build lock."""
        path = self.runtime_directory / "container/versions.lock.json"
        try:
            lock = json.loads(path.read_text())
        except (OSError, ValueError) as error:
            raise ValueError(f"Cannot read GPU architecture from {path}: {error}") from error
        key = "architecture" if self.adapter in {"strata", "radiance"} else "gpu_arch"
        arch = lock.get(key) if isinstance(lock, dict) else None
        if not isinstance(arch, str) or not arch:
            raise ValueError(f"{path}: missing GPU architecture")
        return arch


@dataclass(frozen=True)
class LaunchOptions:
    """Resolved launch settings supplied by any interface."""

    name: str
    models: Path
    logs: Path
    context: int
    draft: str
    vision: str
    port: int
    detached: bool = False
    api_monitor: bool = False
    comfyui_trial_data: Path | None = None


def instance_name(value: str) -> str:
    """Validate a Docker-compatible name that is also a safe log directory name."""
    if not re.fullmatch(r"[a-z0-9][a-z0-9_.-]{0,159}", value):
        raise ValueError("instance must use lowercase letters, digits, dots, dashes or underscores")
    return value


@dataclass(frozen=True)
class AdapterCapabilities:
    """Launch overrides supported by an API server."""

    vision_modes: tuple[str, ...]
    dashboard_path: str
    api_monitor: bool = False
    llm_options: bool = True
    draft_modes: tuple[str, ...] = ("on", "off")
    sync_pi: bool = True


ADAPTER_CAPABILITIES = {
    "tabbyapi": AdapterCapabilities(("on", "off"), dashboard_path="/ui/status"),
    "strata": AdapterCapabilities(("cpu", "off"), dashboard_path="/", api_monitor=True),
    "comfyui": AdapterCapabilities(
        (), dashboard_path="/", llm_options=False, draft_modes=(), sync_pi=False
    ),
    "radiance": AdapterCapabilities(
        ("off",), dashboard_path="/", draft_modes=("off",), sync_pi=False
    ),
}


def dashboard_url(adapter: str, port: int) -> str:
    """Return the browser dashboard on the instance's published loopback port."""
    return f"http://127.0.0.1:{port}{ADAPTER_CAPABILITIES[adapter].dashboard_path}"


def validate_options(options: LaunchOptions, adapter: str = "tabbyapi") -> None:
    """Validate common options and the selected adapter's capabilities."""
    instance_name(options.name)
    if not 1 <= options.port <= 65535:
        raise ValueError("port must be between 1 and 65535")
    if adapter not in ADAPTER_CAPABILITIES:
        raise ValueError(f"Unsupported adapter: {adapter}")
    capabilities = ADAPTER_CAPABILITIES[adapter]
    if options.api_monitor and not capabilities.api_monitor:
        raise ValueError(f"{adapter}: --api-monitor is unsupported")
    if not capabilities.llm_options:
        if (options.context, options.draft, options.vision) != (0, "off", "off"):
            raise ValueError(f"{adapter}: context, drafting and vision overrides are unsupported")
        return
    if options.context < 1024 or options.context > 999999999 or options.context % 256:
        raise ValueError("context must be at least 1024 and a multiple of 256 (at most 9 digits)")
    if adapter == "radiance" and options.context > MAX_RADIANCE_CONTEXT:
        raise ValueError(f"Radiance context cannot exceed {MAX_RADIANCE_CONTEXT}")
    if (
        options.draft not in capabilities.draft_modes
        or options.vision not in capabilities.vision_modes
    ):
        raise ValueError(
            f"{adapter}: draft must be {'/'.join(capabilities.draft_modes)}; "
            f"vision must be {capabilities.vision_modes}"
        )


def resolve_launch_options(
    recipe: Recipe,
    *,
    name: str,
    models: Path,
    logs: Path,
    context: int | None = None,
    draft: str | None = None,
    vision: str | None = None,
    port: int | None = None,
    detached: bool = False,
    api_monitor: bool = False,
) -> LaunchOptions:
    """Fill unset launch options from the recipe's manifest defaults."""
    if not ADAPTER_CAPABILITIES[recipe.adapter].llm_options and any(
        value is not None for value in (context, draft, vision)
    ):
        raise ValueError(f"{recipe.adapter}: --context, --draft and --vision are unsupported")
    return LaunchOptions(
        name,
        models,
        logs,
        recipe.context if context is None else context,
        recipe.draft if draft is None else draft,
        recipe.vision if vision is None else vision,
        recipe.port if port is None else port,
        detached,
        api_monitor,
    )


def image_reference(value: str) -> str:
    """Validate a Docker image argument shared by launch and build commands."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:@-]*", value):
        raise ValueError("invalid image reference")
    return value


def select_image(recipe: Recipe, override: str | None) -> Recipe:
    """Select an image for this invocation without editing the runtime descriptor."""
    if override is None:
        return recipe
    if recipe.adapter == "radiance":
        if override != recipe.image:
            raise ValueError(f"{recipe.name}: requires the pinned Radiance image {recipe.image}")
        return recipe
    if recipe.selection is not None and override != recipe.image:
        raise ValueError(f"{recipe.name}: image override disagrees with verified runtime")
    image = image_reference(override)
    return replace(recipe, image=image, image_override=image)


def local_selections(recipe: str, *, prefix: Path | None = None) -> list[str]:
    stack = read_selection((prefix or paths.runtime_prefix()).resolve(), recipe)
    return [entry.trial for entry in stack.entries] if stack else []


def runtime_settings(runtime: Path, *, bounded: bool = False) -> dict[str, str]:
    path = runtime / "runtime.json"
    settings = json.loads(read_bounded_record(path) if bounded else path.read_text())
    required = {"adapter", "engine", "image"}
    optional = {"engine_version", "engine_source_version"}
    if not isinstance(settings, dict) or set(settings) - optional != required:
        raise ValueError("runtime must define adapter, engine, and image")
    if any(not isinstance(value, str) or not value.strip() for value in settings.values()):
        raise ValueError("runtime fields must be nonempty strings")
    if (settings["adapter"], settings["engine"]) not in {
        ("tabbyapi", "exllamav3"),
        ("strata", "strata"),
        ("comfyui", "comfyui"),
        ("radiance", "radiance"),
    }:
        raise ValueError("Unsupported adapter/engine combination")
    image_reference(settings["image"])
    return settings


def apply_runtime_pin(canonical: Recipe, snapshot: Path, pin: RuntimePin) -> Recipe:
    """Apply only a verified runtime closure to the canonical recipe."""
    if canonical.adapter == "radiance":
        raise ValueError(f"{canonical.name}: Radiance does not support runtime adoption")
    runtime = pin.directory(snapshot)
    source = runtime.parents[1] if "/" in pin.runtime else runtime
    if pin.runtime.split("/")[0] != canonical.runtime.split("/")[0]:
        raise ValueError(f"{canonical.name}: selected runtime belongs to another family")
    if runtime_inputs(runtime, source) != pin.inputs:
        raise ValueError(f"{canonical.name}: verified runtime inputs changed at {runtime}")
    settings = runtime_settings(runtime)
    if (settings["adapter"], settings["engine"]) != (canonical.adapter, canonical.engine):
        raise ValueError(f"{canonical.name}: selected runtime has an incompatible adapter")
    if canonical.adapter != "comfyui":
        for entry in ("serve.py", "prepare_models.py"):
            if "--runtime-pin" not in (source / "scripts" / entry).read_text():
                raise ValueError(f"{source}: runtime cannot accept the launcher runtime pin")
    return replace(
        canonical,
        runtime=pin.runtime,
        runtime_directory=runtime,
        image=pin.image,
        engine_version=settings.get("engine_version"),
        engine_source_version=settings.get("engine_source_version"),
    )


def validate_selection(canonical: Recipe, snapshot: Path, stack: SelectionStack) -> None:
    if stack.recipe != canonical.name or installed_registry(snapshot) != stack.registry:
        raise ValueError(f"{canonical.name}: selection belongs to another registry or recipe")
    if recipe_inputs(canonical.directory) != stack.recipe_inputs:
        raise ValueError(f"{canonical.name}: canonical recipe inputs differ from verified inputs")


def require_selected_root(recipe: Recipe, models: Path) -> None:
    if (selection := recipe.selection) and str(models.expanduser().resolve()) != selection.models:
        raise ValueError(
            f"{recipe.name}: selected runtime was verified only for {selection.models}"
        )


def refresh_selected_recipe(recipe: Recipe, prefix: Path) -> Recipe:
    """Re-read a managed selection before using an in-memory approval."""
    directory = prefix / "app/recipes"
    if recipe.directory.parent != directory:
        if recipe.selection is not None:
            raise ValueError("Verified selection belongs to another runtime prefix")
        return recipe
    return discover_recipes(directory, name=recipe.name, prefix=prefix)[recipe.name]


def discover_recipes(
    directory: Path,
    *,
    local: bool = True,
    name: str | None = None,
    prefix: Path | None = None,
    bounded: bool = False,
) -> dict[str, Recipe]:
    """Read recipe-local manifests; reject malformed or unsupported definitions."""
    recipes = {}
    prefix = (prefix or paths.runtime_prefix()).expanduser().resolve()
    snapshot = prefix / "app"
    installed_recipes = snapshot / "recipes"
    installed = local and (
        directory.absolute() == installed_recipes or directory.resolve() == installed_recipes
    )
    common_fields = {"runtime", "port"}
    llm_fields = {"context", "draft", "vision"}
    manifests = (
        sorted(directory.glob("*/config/launch.json"))
        if name is None
        else [directory / instance_name(name) / "config/launch.json"]
    )
    for manifest in manifests:
        try:
            if (installed or bounded) and manifest.resolve() != manifest:
                raise ValueError("redirected canonical recipe manifest")
            data = json.loads(read_bounded_record(manifest) if bounded else manifest.read_text())
            if not isinstance(data, dict) or not common_fields <= data.keys():
                raise ValueError("expected fields: runtime and port plus adapter defaults")
            for key in {"runtime", "draft", "vision"} & data.keys():
                if not isinstance(data[key], str) or not data[key].strip():
                    raise ValueError(f"{key} must be a nonempty string")
            for key in {"port", "context"} & data.keys():
                if type(data[key]) is not int:
                    raise ValueError(f"{key} must be an integer")
            identifier = runtime_identifier(data["runtime"])
            runtime = manifest.parents[3] / "runtimes" / identifier
            descriptor = runtime / "runtime.json"
            if (installed or bounded) and descriptor.resolve() != descriptor:
                raise ValueError("redirected canonical runtime descriptor")
            runtime = runtime.resolve()
            settings = runtime_settings(runtime, bounded=bounded)
            capabilities = ADAPTER_CAPABILITIES[settings["adapter"]]
            fields = common_fields | llm_fields if capabilities.llm_options else common_fields
            if set(data) != fields:
                raise ValueError(f"expected fields: {', '.join(sorted(fields))}")
            if not capabilities.llm_options:
                data.update(context=0, draft="off", vision="off")
            image_reference(settings["image"])
            source = runtime.parents[1] if "/" in data["runtime"] else runtime
            if not (source / "scripts" / serving_script(settings["adapter"])).is_file():
                raise ValueError("runtime serving entry point is missing")
            folder = manifest.parent.parent.resolve()
            recipe = Recipe(
                folder.name,
                folder,
                runtime_directory=runtime,
                runtime=identifier,
                port=data["port"],
                context=data["context"],
                draft=data["draft"],
                vision=data["vision"],
                adapter=settings["adapter"],
                engine=settings["engine"],
                image=settings["image"],
                engine_version=settings.get("engine_version"),
                engine_source_version=settings.get("engine_source_version"),
            )
            validate_options(
                LaunchOptions(
                    recipe.name,
                    folder,
                    folder,
                    recipe.context,
                    recipe.draft,
                    recipe.vision,
                    recipe.port,
                ),
                recipe.adapter,
            )
            if installed and (stack := read_selection(prefix, manifest.parents[1].name)):
                validate_selection(recipe, snapshot, stack)
                recipe = replace(apply_runtime_pin(recipe, snapshot, stack.active), selection=stack)
            recipes[recipe.name] = recipe
        except (OSError, ValueError, TypeError) as error:
            raise ValueError(f"{manifest}: {error}") from error
    return recipes


def mount(source: Path, destination: str, readonly: bool = False) -> list[str]:
    """Return a bind mount, rejecting Docker CSV delimiters in host paths."""
    if "," in str(source) or "\n" in str(source):
        raise ValueError(f"Mount path contains a comma or newline: {source}")
    suffix = ",readonly" if readonly else ""
    return ["--mount", f"type=bind,src={source},dst={destination}{suffix}"]


COMFYUI_MODELS = "/opt/src/ComfyUI/models"


def serving_script(adapter: str) -> str:
    """Return the runtime-side serving entry point for an adapter."""
    return "serve.sh" if adapter == "radiance" else "serve.py"


def engine_command(recipe: Recipe, options: LaunchOptions) -> list[str]:
    """Translate launch options into the recipe's native entry point."""
    if recipe.adapter not in ADAPTER_CAPABILITIES:
        raise ValueError(f"No serving adapter for {recipe.name}")
    if recipe.adapter == "radiance":
        return ["/bin/sh", f"/runtime/scripts/{serving_script(recipe.adapter)}"]
    if recipe.adapter == "comfyui":
        return [
            "python3",
            "/runtime/scripts/serve.py",
            "--runtime-lock",
            str(
                Path("/runtime")
                / recipe.runtime_directory.relative_to(recipe.runtime_source)
                / "container/versions.lock.json"
            ),
            "--port",
            str(recipe.port),
            "--models",
            COMFYUI_MODELS,
        ]
    return [
        "python3",
        "/runtime/scripts/serve.py",
        "--draft",
        options.draft,
        "--vision",
        options.vision,
        "--context",
        str(options.context),
        "--recipe",
        f"/recipes/{recipe.name}",
        "--runtime-pin",
        recipe.runtime,
        *(["--api-monitor"] if options.api_monitor else []),
    ]


def start_command(
    recipe: Recipe,
    options: LaunchOptions,
    *,
    groups: list[int],
    uid: int,
    gid: int,
    repo_scripts: Path | None = None,
    warn: Callable[[str], None] | None = None,
    radiance_gpu: RadianceDevice | None = None,
) -> list[str]:
    """Build Docker argv without changing files; report optional assets omitted for safety."""
    validate_options(options, recipe.adapter)
    require_selected_root(recipe, options.models)
    models, logs = options.models, options.logs
    port, detached = options.port, options.detached
    command = [
        "sudo",
        "docker",
        "run",
        "--rm",
        "--pull=never",
        "--init",
        "--name",
        "llm-recipes-" + instance_name(options.name),
    ]
    for key, value in {
        "managed": "true",
        "recipe": recipe.name,
        "runtime": recipe.runtime,
        "adapter": recipe.adapter,
        "engine": recipe.engine,
        "instance": options.name,
    }.items():
        command += ["--label", f"io.llm-recipes.{key}={value}"]
    if detached:
        command.append("--detach")
    if recipe.adapter == "strata":
        command += [
            "--ulimit",
            "memlock=-1:-1",
            # Docker reads suffixed units such as "2g" as decimal; pass exact bytes.
            "--shm-size",
            str(2 * 1024**3),
            "--stop-timeout",
            "120",
        ]
    command += ["--user", f"{uid}:{gid}"]
    if recipe.adapter == "radiance":
        command += radiance_gpu_args(radiance_gpu)
        config = render_radiance_settings(
            recipe.directory, port=recipe.port, context=options.context
        )
        command += ["--env", f"LLM_RECIPES_RADIANCE_CONFIG={config}"]
    else:
        command += gpu_access_args(groups)
    command += [
        "--publish",
        f"127.0.0.1:{port}:{recipe.port}",
    ]
    for setting in (
        "XDG_CACHE_HOME=/cache",
        "HF_HOME=/cache/huggingface",
        "HF_HUB_OFFLINE=1",
        "TRITON_CACHE_DIR=/cache/triton",
        "PYTHONUNBUFFERED=1",
    ):
        command += ["--env", setting]
    command += mount(recipe.directory, f"/recipes/{recipe.name}", readonly=True)
    command += mount(recipe.runtime_source, "/runtime", readonly=True)
    command += mount(
        recipe.container_scripts
        if recipe.selection is not None
        else repo_scripts or Path(__file__).resolve().parent,
        "/repo-scripts",
        readonly=True,
    )
    writable_root = _writable_root(options)
    if recipe.adapter != "comfyui":
        command += mount(models, "/models", readonly=True)
    cache = artifact_path(writable_root, ".cache")
    command += mount(cache, "/cache")
    command += mount(logs, "/logs")
    if recipe.adapter == "comfyui":
        command += ["--env", "HOME=/cache"]
        smoke_only = options.comfyui_trial_data is not None
        for name, checkpoint in serving_checkpoints(
            recipe.directory, smoke_only=smoke_only
        ).items():
            try:
                source = checkpoint.path(models)
                verify_checkpoint_for_use(checkpoint, source)
            except FileNotFoundError:
                if smoke_only:
                    raise
                continue
            except (OSError, ValueError) as error:
                if smoke_only:
                    raise
                warning = (
                    f"Skipping optional ComfyUI model {name}: {error}. "
                    "Restore the locked file or move it aside and prepare it again."
                )
                if warn is None:
                    print(f"warning: {warning}", file=sys.stderr)
                else:
                    warn(warning)
                continue
            command += mount(source, f"{COMFYUI_MODELS}/{name}", readonly=True)
        for name, source in comfyui_storage(recipe, writable_root).items():
            command += mount(source, f"/comfy-data/{name}")
    return [*command, recipe.image, *engine_command(recipe, options)]


def gpu_access_args(groups: list[int]) -> list[str]:
    """Container arguments granting AMD compute and render access for the given groups."""
    group_arguments: list[str] = []
    for group in sorted(set(groups)):
        group_arguments += ["--group-add", str(group)]
    return [*group_arguments, "--device=/dev/kfd", "--device=/dev/dri"]


def gpu_groups() -> list[int]:
    """Read AMD device group IDs; fail before launch when devices are absent."""
    kfd = Path("/dev/kfd")
    renders = sorted(Path("/dev/dri").glob("renderD*"))
    if not kfd.exists() or not renders:
        raise ValueError("AMD devices missing: /dev/kfd and /dev/dri/renderD* are required")
    return [node.stat().st_gid for node in [kfd, *renders]]


def _writable_root(options: LaunchOptions) -> Path:
    return options.comfyui_trial_data or options.models


def comfyui_storage(recipe: Recipe, data_root: Path) -> dict[str, Path]:
    """Writable ComfyUI bind sources, separate from the read-only model mount."""
    return {
        name: artifact_path(data_root, str(recipe.data_subpath / name))
        for name in ("input", "output", "user")
    }


def prepare_start(recipe: Recipe, options: LaunchOptions) -> None:
    """Validate writable mount inputs and create runtime directories on the host."""
    validate_options(options, recipe.adapter)
    writable_root = _writable_root(options)
    if recipe.adapter == "comfyui":
        cache = artifact_path(writable_root, ".cache")
        for source in (*comfyui_storage(recipe, writable_root).values(), cache):
            paths.create_managed_directory(source)
    if not options.models.is_dir():
        raise ValueError(f"Model directory does not exist: {options.models}")
    if not (recipe.runtime_source / "scripts" / serving_script(recipe.adapter)).is_file():
        raise ValueError(f"Missing serving entry point in {recipe.directory}")
    if recipe.adapter != "comfyui":
        paths.create_managed_directory(artifact_path(writable_root, ".cache"))
    reserve_output(
        paths.runtime_prefix(),
        writable_root,
        recipe.name,
        options.logs,
        "logs",
        allow_legacy=True,
    )


def lifecycle_command(action: str, name: str, follow: bool = False) -> list[str]:
    """Build commands addressing a named instance without recipe lookup."""
    container = "llm-recipes-" + instance_name(name)
    if action == "status":
        return ["sudo", "docker", "inspect", "--format", "{{.State.Status}}", container]
    if action == "logs":
        return ["sudo", "docker", "logs", *(["--follow"] if follow else []), container]
    if action == "stop":
        return ["sudo", "docker", "stop", container]
    raise ValueError(f"Unsupported lifecycle operation: {action}")


def status_query_command(name: str) -> list[str]:
    """Query one exact container name; a successful empty listing means absence."""
    container = "llm-recipes-" + instance_name(name)
    return [
        "sudo",
        "docker",
        "container",
        "ls",
        "--all",
        "--filter",
        f"name=^/{re.escape(container)}$",
        "--format",
        "{{.State}}",
    ]


def running_command() -> list[str]:
    """List running instances using Docker labels rather than local state files."""
    return [
        "sudo",
        "docker",
        "ps",
        "--filter",
        "label=io.llm-recipes.managed=true",
        "--format",
        'table {{.Label "io.llm-recipes.instance"}}\t'
        '{{.Label "io.llm-recipes.recipe"}}\t{{.Status}}\t{{.Ports}}',
    ]


INSTANCE_FIELDS = ("instance", "recipe", "status", "ports")


def instances_command() -> list[str]:
    """Build a tab-separated listing of managed instances for machine consumers."""
    return [
        "sudo",
        "docker",
        "ps",
        "--filter",
        "label=io.llm-recipes.managed=true",
        "--format",
        '{{.Label "io.llm-recipes.instance"}}\t{{.Label "io.llm-recipes.recipe"}}'
        "\t{{.Status}}\t{{.Ports}}",
    ]


def parse_instances(output: str) -> list[dict[str, str]]:
    """Parse ``instances_command`` output into one record per non-empty line."""
    records: list[dict[str, str]] = []
    for line in output.splitlines():
        if not line.strip():
            continue
        values = line.rstrip("\n").split("\t", len(INSTANCE_FIELDS) - 1)
        if len(values) != len(INSTANCE_FIELDS):
            raise ValueError(f"unexpected instance listing line: {line!r}")
        records.append(dict(zip(INSTANCE_FIELDS, values, strict=True)))
    return records


def run_command(command: list[str]) -> int:
    """Run a foreground command with inherited streams and return its exit status.

    Detached Docker starts return immediately. Interactive frontends may provide
    their own process runner without changing recipe discovery or command planning.
    """
    return subprocess.run(command, check=False).returncode


def refresh_sudo_ticket() -> None:
    """Ask sudo for credentials once, up front, so later ``sudo -n`` calls never prompt.

    Raises:
        ValueError: elevation could not be obtained; the caller should abort.
    """
    print("Docker commands need sudo; entering credentials once...", file=sys.stderr)
    if subprocess.run(["sudo", "-v"], check=False).returncode != 0:
        raise ValueError("sudo credentials were not accepted; cannot manage containers")


FACTS_NAME = "facts.json"


def image_inspect_command(image: str) -> list[str]:
    """Non-interactive Docker inspection of an image reference for its digests."""
    return ["sudo", "-n", "docker", "image", "inspect", "--format", "{{json .}}", image]


def parse_image_inspect(text: str) -> dict[str, object]:
    """Extract the image ID and repository digests from ``image_inspect_command`` output.

    Raises:
        ValueError: the output is not one Docker image object.
    """
    try:
        data = json.loads(text.strip())
    except json.JSONDecodeError as error:
        raise ValueError(f"unexpected image inspection output: {text[:80]!r}") from error
    if not isinstance(data, dict):
        raise ValueError("image inspection did not return one object")
    digests = data.get("RepoDigests")
    return {
        "image_id": data.get("Id"),
        "image_digests": digests if isinstance(digests, list) else [],
    }


def file_sha256(path: Path) -> str:
    """Hex SHA-256 of a file's contents."""
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        for chunk in iter(lambda: handle.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def recipe_config_files(recipe: Recipe) -> list[Path]:
    """Recipe configuration files that pin the served behaviour, in stable order."""
    if recipe.adapter == "comfyui":
        return [recipe.directory / "config" / name for name in ("launch.json", "models.lock.json")]
    engine_file = {"tabbyapi": "tabby.yml", "strata": "strata.json", "radiance": "radiance.yaml"}[
        recipe.adapter
    ]
    names = ("launch.json", engine_file, "models.lock.json")
    return [recipe.directory / "config" / name for name in names]


def start_facts(
    recipe: Recipe,
    options: LaunchOptions,
    *,
    host: dict[str, object],
    image: dict[str, object],
    started_at: str,
) -> dict[str, object]:
    """Assemble the instance ``facts.json`` document: what this start actually ran."""
    config_hashes: dict[str, str] = {}
    for config in recipe_config_files(recipe):
        if config.is_file():
            config_hashes[config.name] = file_sha256(config)
    runtime_inputs: dict[str, object] = {}
    for key, relative_path in (
        ("descriptor", "runtime.json"),
        ("versions", "container/versions.lock.json"),
    ):
        path = recipe.runtime_directory / relative_path
        if path.is_file():
            contents = path.read_bytes()
            config_hashes[path.name] = hashlib.sha256(contents).hexdigest()
            try:
                runtime_inputs[key] = json.loads(contents)
            except json.JSONDecodeError as error:
                raise ValueError(f"Invalid runtime metadata {path}: {error}") from error
    writable_root = _writable_root(options)
    return {
        "started_at": started_at,
        "instance": options.name,
        "recipe": recipe.name,
        "runtime": recipe.runtime,
        "adapter": recipe.adapter,
        "engine": recipe.engine,
        "image": {"reference": recipe.image, **image},
        "options": {
            "port": options.port,
            **(
                {"context": options.context, "draft": options.draft, "vision": options.vision}
                if ADAPTER_CAPABILITIES[recipe.adapter].llm_options
                else {}
            ),
            "detached": options.detached,
            **({"api_monitor": True} if options.api_monitor else {}),
        },
        "mounts": {
            "recipe": str(recipe.directory),
            "runtime": str(recipe.runtime_source),
            "models": str(options.models),
            "cache": str(writable_root / ".cache"),
            "logs": str(options.logs),
            **(
                {name: str(path) for name, path in comfyui_storage(recipe, writable_root).items()}
                if recipe.adapter == "comfyui"
                else {}
            ),
        },
        "config_sha256": config_hashes,
        "runtime_inputs": runtime_inputs,
        "host": host,
    }


def write_json_atomic(path: Path, data: object) -> None:
    """Write JSON through a temporary file and rename, so readers never see partial data."""
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(json.dumps(data, indent=2) + "\n")
    os.replace(temporary, path)


def _capture_quiet(command: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(command, check=False, capture_output=True, text=True, timeout=15)


def record_start_facts(
    recipe: Recipe,
    options: LaunchOptions,
    *,
    container_id: str | None = None,
    image_id: str | None = None,
    run: Callable[[list[str]], subprocess.CompletedProcess[str]] | None = None,
    engine: DockerEngine | None = None,
    host: Callable[[], dict[str, object]] | None = None,
    started_at: Callable[[], str] = lambda: datetime.now(UTC).isoformat(timespec="seconds"),
) -> dict[str, object]:
    """Collect image identity and host facts, and atomically write the instance facts file.

    Returns the written document. The image must already be present locally; a missing
    image or an unwritable log directory raises; callers decide whether to abort or warn.
    """
    inspect = run if run is not None else _capture_quiet
    command = image_inspect_command(image_id or recipe.image)
    if engine is not None:
        command = engine.argv(*command[3:])
    inspection = inspect(command)
    if inspection.returncode:
        raise ValueError((inspection.stderr.strip() or "docker image inspect failed")[:200])
    facts = start_facts(
        recipe,
        options,
        host=host()
        if host is not None
        else host_facts.collect(architecture=recipe.gpu_architecture()),
        image=parse_image_inspect(inspection.stdout),
        started_at=started_at(),
    )
    if container_id is not None:
        facts["container_id"] = container_id
    write_json_atomic(options.logs / FACTS_NAME, facts)
    return facts


@contextmanager
def comfyui_data_guard(models: Path, *, exclusive: bool) -> Iterator[int]:
    """Prevent launcher starts from overlapping an adoption backup."""
    with ExitStack() as guards:
        try:
            descriptor = guards.enter_context(
                file_guard(models / ".comfyui-data.lock", exclusive=exclusive)
            )
        except OperationBusy as error:
            raise ValueError("Stop ComfyUI or wait for its adoption backup to finish") from error
        yield descriptor


@contextmanager
def serving_guard(recipe: Recipe, models: Path) -> Iterator[tuple[int, ...]]:
    """Exclude installation, conflicting artifact operations, and ComfyUI backups."""
    from preparation_recovery import require_no_interrupted_jobs

    prefix = paths.runtime_prefix().expanduser().resolve()
    with ExitStack() as guards:
        locks = [guards.enter_context(file_guard(prefix / ".install.lock", exclusive=False))]
        if recipe.adapter == "comfyui":
            locks.append(guards.enter_context(comfyui_data_guard(models, exclusive=False)))
        locks.append(guards.enter_context(data_guard(models, exclusive=False)))
        require_no_interrupted_jobs(prefix, models)
        yield tuple(locks)


def start_with_facts(
    recipe: Recipe,
    options: LaunchOptions,
    command: list[str],
    run: Callable[[list[str]], int],
    *,
    interactive: bool = True,
) -> tuple[int, str | None]:
    """Publish facts once Docker starts the particular container created by this command."""
    try:
        engine = DockerEngine.current(interactive=interactive)
        if recipe.adapter == "radiance":
            from build_runtime import verified_radiance_image

            position = len(command) - len(engine_command(recipe, options)) - 1
            if position < 3 or command[position] != recipe.image:
                raise ValueError("Unexpected Radiance serving image argument")
            daemon = engine.identity()
            identity = verified_radiance_image(
                recipe.runtime_source, recipe.runtime_directory, engine
            )
            command = [*command[:position], identity, *command[position + 1 :]]
            container = create_serving_container(command, engine, expected_daemon=daemon)
        else:
            container = create_serving_container(command, engine)
    except subprocess.CalledProcessError as error:
        detail = (error.stderr or "").strip() or "Docker could not create the container"
        return error.returncode, detail
    argv = container.start_command(attached=not options.detached)
    observe = DockerEngine(engine.endpoint, interactive=False)
    finished = threading.Event()
    failure: str | None = None
    pi_warning: str | None = None

    def publish() -> bool:
        nonlocal failure, pi_warning
        try:
            result = _capture_quiet(
                observe.argv(
                    "container",
                    "inspect",
                    "--format",
                    "{{.State.Running}} {{.Image}}",
                    container.identity,
                )
            )
            if result.returncode:
                failure = result.stderr.strip() or "container inspection failed"
                return False
            running, image_id = result.stdout.split()
            if running != "true":
                return False
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failure = str(error)
            return True

        if ADAPTER_CAPABILITIES[recipe.adapter].sync_pi:
            try:
                pi_config.sync_recipe(
                    recipe.directory / "config/pi.models.json",
                    options.port,
                    options.context,
                    options.vision,
                )
            except ValueError as error:
                if options.detached:
                    pi_warning = f"warning: {error}"
                else:
                    print(f"warning: {error}", file=sys.stderr, flush=True)
        try:
            record_start_facts(
                recipe, options, container_id=container.identity, image_id=image_id, engine=observe
            )
            failure = None
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            failure = str(error)
        return True

    def watch() -> None:
        while not finished.is_set():
            if publish():
                return
            finished.wait(0.2)

    if options.detached:
        status = run(argv)
        if status == 0 and not publish() and failure is None:
            failure = "Docker did not confirm a running container"
    else:
        watcher = threading.Thread(target=watch, name="launch-facts")
        watcher.start()
        try:
            status = run(argv)
        finally:
            finished.set()
            watcher.join()

    warning = f"warning: {FACTS_NAME} was not written: {failure}" if failure else None
    return status, "\n".join(filter(None, (warning, pi_warning))) or None

"""Read-only workstation diagnostics for prepared container recipes."""

import json
import stat
import subprocess
from dataclasses import dataclass
from pathlib import Path
from types import ModuleType
from typing import Any
from urllib.parse import urlsplit

from build_runtime import verified_radiance_image
from check_comfyui import load_checkpoint, read_object
from command_hints import command_hint
from docker_endpoint import DockerEngine
from exl3_artifacts import (
    check_conversion,
    check_locked_file,
    check_source_preparation,
    conversion_matches,
    conversion_path,
    locked_files,
    receipt_path,
    recipe_prepared_root,
    source_path,
)
from launcher import Recipe
from model_artifacts import (
    artifact_path,
    file_info,
    sha256,
    source_bundle,
    strata_pack_path,
    strata_requires_hadamard,
    verify_output_receipt,
)
from prepare_comfyui_models import verify_checkpoint
from private_records import read_bounded_record
from radiance_gpu import radiance_device
from radiance_models import inspect_model
from radiance_settings import render_radiance_settings


@dataclass(frozen=True)
class Finding:
    """One diagnostic result and an actionable explanation."""

    name: str
    status: str
    detail: str
    code: str = ""


def read_json(path: Path, *, bounded: bool = False) -> dict[str, Any]:
    """Read metadata, rejecting non-object documents."""
    # Every caller reports read failures as findings; see the handlers in this module.
    try:
        data = json.loads(read_bounded_record(path) if bounded else path.read_text())
    except json.JSONDecodeError as error:
        raise ValueError(f"Invalid JSON in {path}: {error}") from error
    if not isinstance(data, dict):
        raise ValueError(f"Expected an object: {path}")
    return data


def inspect_command(name: str, arguments: list[str], fix: str) -> Finding:
    """Run bounded, noninteractive Docker inspection without starting a container."""
    try:
        result = subprocess.run(
            ["sudo", "-n", "docker", *arguments],
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if result.returncode:
            missing = arguments[:2] == ["image", "inspect"] and (
                "no such image:" in result.stderr.lower()
            )
            return Finding(
                name,
                "FAIL",
                f"{result.stderr.strip() or 'Inspection failed'}. {fix}",
                code="missing" if missing else "unavailable",
            )
        return Finding(name, "PASS", result.stdout.strip())
    except (OSError, subprocess.TimeoutExpired) as error:
        return Finding(name, "FAIL", f"{error}. {fix}", code="unavailable")


def check_radiance_image(recipe: Recipe) -> Finding:
    """Observe the pinned build without starting a container or refreshing credentials."""
    try:
        engine = DockerEngine.current(interactive=False)
        identity = verified_radiance_image(recipe.runtime_source, recipe.runtime_directory, engine)
    except subprocess.CalledProcessError as error:
        detail = str(error.stderr or "Docker image inspection failed").strip()
        if "no such image:" in detail.lower():
            return Finding("Image", "FAIL", detail, code="missing")
        return Finding("Image", "FAIL", detail, code="unavailable")
    except (OSError, subprocess.TimeoutExpired) as error:
        return Finding("Image", "FAIL", str(error), code="unavailable")
    except ValueError as error:
        return Finding("Image", "FAIL", str(error), code="invalid")
    return Finding("Image", "PASS", identity)


def failure_code(error: BaseException) -> str:
    """Preserve filesystem observation failures through contextual exception wrappers."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, FileNotFoundError):
            return "missing"
        if isinstance(cause, OSError):
            return "unavailable"
        cause = cause.__cause__
    return "invalid"


def require_file(path: Path) -> None:
    """Check that an artifact exists and is nonempty without reading model weights."""
    try:
        info = path.stat()
    except FileNotFoundError as error:
        raise ValueError(f"Missing or empty file: {path}") from error
    if not stat.S_ISREG(info.st_mode) or info.st_size == 0:
        raise ValueError(f"Missing or empty file: {path}")


STRATA_PACK_FILES = (
    "native_experts.txt",
    "index.txt",
    "dense.bin",
    "tokenizer/tokenizer.json",
    "tokenizer/chat_template.jinja",
    "tokenizer/vocab.json",
)
STRATA_DRAFT_FILES = ("experts.bin", "dense.bin", "dense.txt", "draft_vocab.bin")


def _strata_required_files(draft: bool, pack: Path) -> list[str]:
    """Artifact paths a prepared strata recipe must contain."""
    files = [str(pack / name) for name in STRATA_PACK_FILES]
    if draft:
        files.extend(f"mtp/rt/{name}" for name in STRATA_DRAFT_FILES)
    return files


def check_prepared(
    recipe: Recipe, models: Path, *, verify: bool = False, recorded_metadata: bool = False
) -> Finding:
    """Check locked preparation metadata and artifacts for the recipe's default capabilities."""
    try:
        root = models / recipe.data_subpath
        if recipe.adapter == "comfyui":
            checkpoint = load_checkpoint(recipe)
            path = checkpoint.path(models)
            try:
                verify_checkpoint(checkpoint, path, checksum=verify)
            except FileNotFoundError:
                return Finding(
                    "Prepared models",
                    "WARN",
                    f"Optional checkpoint missing: {path}. "
                    "ComfyUI can start; prepare the optional checkpoint to test generation.",
                )
            verified = "checksum" if verify else "size"
            return Finding("Prepared models", "PASS", f"Checkpoint {verified} verified: {path}")
        if recipe.adapter == "radiance":
            path = inspect_model(recipe.directory, models, verify=verify)
            checked = "SHA-256" if verify else "receipt and file metadata"
            return Finding("Prepared models", "PASS", f"Radiance {checked} verified: {path}")
        if recipe.adapter not in {"strata", "tabbyapi"}:
            raise ValueError(f"Unsupported preparation adapter: {recipe.adapter}")
        lock = read_json(recipe.directory / "config/models.lock.json")
        versions = read_json(recipe.runtime_directory / "container/versions.lock.json")
        if recipe.adapter == "strata":
            _check_strata_preparation(
                lock, versions, root, recipe, verify=verify, recorded_metadata=recorded_metadata
            )
        else:
            prepared = recipe_prepared_root(
                models / recipe.data_subpath, recipe.runtime, recipe.runtime_directory.name
            )
            if recorded_metadata:
                _check_exl3_metadata(recipe, models, prepared, lock, versions)
            else:
                check_source_preparation(models, prepared, lock["target"], verify=verify)
                if recipe.draft == "on":
                    check_conversion(prepared, lock, versions, verify=verify)
        return Finding("Prepared models", "PASS", f"Metadata and required artifacts: {root}")
    except (OSError, ValueError, KeyError, TypeError) as error:
        code = failure_code(error)
        if code == "unavailable":
            action = "Check artifact access."
        elif recipe.adapter == "radiance" and code == "invalid":
            action = "Review the locked model and preparation receipt; no files were changed."
        else:
            action = "Preparation is required."
        return Finding("Prepared models", "FAIL", f"{error}. {action}", code=code)


def strata_weight_path(root: Path, lock: dict[str, Any], name: str) -> Path:
    """Locate a published GGUF on the host or in the container."""
    projector = lock.get("projector")
    if projector and name == projector["source"]:
        return artifact_path(source_bundle(root.parents[1], projector["model_id"]), name)
    return artifact_path(source_bundle(root.parents[1], lock["model_id"]), name)


def _check_strata_preparation(
    lock: dict[str, Any],
    versions: dict[str, Any],
    root: Path,
    recipe: Recipe,
    *,
    verify: bool = False,
    recorded_metadata: bool = False,
) -> None:
    """Verify the strata receipt, the locked weight sizes, and the pack layout."""
    key = recipe.runtime_directory.name if "/" in recipe.runtime else "base"
    prepared = root / "prepared" / key
    pack_lock = {key: value for key, value in lock.items() if key != "projector"}
    if verify:
        artifact_path(prepared, "prepared.json")
    receipt = read_json(prepared / "prepared.json", bounded=recorded_metadata)
    if receipt.get("models") != pack_lock or receipt.get("image") != versions:
        raise ValueError("Preparation receipt differs from model or runtime lock")
    if recorded_metadata:
        if receipt.get("artifact_schema") != 1:
            raise ValueError(
                f"Verification is unconfirmed without a recorded inventory: {prepared}"
            )
        _check_strata_metadata(recipe, lock, root, prepared)
    elif "artifact_schema" in receipt:
        layout = {"pack": str(strata_pack_path(lock))}
        if recipe.draft == "on":
            layout["mtp"] = "mtp/rt"
        required: list[str] = []
        if verify:
            pack = strata_pack_path(lock)
            required = _strata_required_files(recipe.draft == "on", pack)
            with artifact_path(prepared, str(pack / "native_experts.txt")).open() as index:
                if strata_requires_hadamard(index.readline()):
                    required.append(str(pack / "hadamard.txt"))
        verify_output_receipt(prepared, layout, verify=verify, required=required)
    elif verify:
        raise ValueError(f"Missing verified artifact inventory: {prepared}")
    projector = lock.get("projector")
    if projector and recipe.vision == "cpu":
        path = artifact_path(root / "prepared", projector["path"])
        require_file(path)
        if path.stat().st_size != projector["size_bytes"]:
            raise ValueError(f"Size differs from projector lock: {path}")
        if verify and sha256(path) != projector["sha256"]:
            raise ValueError(f"Projector checksum differs from the lock: {path}")
    for item in lock["files"]:
        if projector and item["path"] == projector["source"]:
            continue
        path = strata_weight_path(root, lock, item["path"])
        require_file(path)
        if path.stat().st_size != item["size_bytes"]:
            raise ValueError(f"Size differs from model lock: {path}")
        if verify and sha256(path) != item["sha256"]:
            raise ValueError(f"Model checksum differs from the lock: {path}")
    for filename in _strata_required_files(recipe.draft == "on", strata_pack_path(lock)):
        require_file(prepared / filename)


def _check_strata_metadata(
    recipe: Recipe, lock: dict[str, Any], root: Path, prepared: Path
) -> None:
    inventory = read_json(artifact_path(prepared, "artifacts.json"), bounded=True)
    if inventory.get("schema") != 1:
        raise ValueError(f"Unsupported preparation inventory: {prepared}")
    projector = lock.get("projector")
    if projector and recipe.vision == "cpu":
        _check_recorded_files(root / "prepared", inventory["projector"], {projector["path"]})
    shards = {
        spec["path"]
        for spec in lock["files"]
        if not projector or spec["path"] != projector["source"]
    }
    source = source_bundle(root.parents[1], lock["model_id"])
    _check_recorded_files(source, inventory["shards"], shards)
    pack = prepared / strata_pack_path(lock)
    required: set[str] = set(STRATA_PACK_FILES)
    header = read_bounded_record(artifact_path(pack, "native_experts.txt")).partition(b"\n")[0]
    if strata_requires_hadamard(header.decode()):
        required.add("hadamard.txt")
    _check_recorded_files(pack, inventory["pack"]["files"], required)
    if recipe.draft == "on":
        _check_recorded_files(
            prepared / "mtp/rt", inventory["mtp"]["files"], set(STRATA_DRAFT_FILES)
        )


def _check_exl3_metadata(
    recipe: Recipe, models: Path, prepared: Path, lock: dict[str, Any], versions: dict[str, Any]
) -> None:
    target = lock["target"]
    source = source_path(models, target)
    identities = {
        name: check_locked_file(artifact_path(source, name), spec, verify=False)
        for name, spec in locked_files(target).items()
    }
    receipt = receipt_path(prepared, target)
    if read_json(receipt, bounded=True) != {"source": target, "identities": identities}:
        raise ValueError(f"Stale EXL3 source verification: {receipt}")
    if recipe.draft == "on":
        converted = conversion_path(prepared, lock)
        saved = read_json(artifact_path(converted, "prepared.json"), bounded=True)
        if not conversion_matches(saved, lock) or saved.get("build") != versions:
            raise ValueError(f"Draft conversion lock differs: {converted}")
        _check_recorded_files(converted, saved["inventory"], {"config.json"})


def _check_recorded_files(folder: Path, records: object, required: set[str]) -> None:
    if not isinstance(records, dict) or not required <= records.keys():
        raise ValueError(f"Incomplete artifact inventory: {folder}")
    for name, item in records.items():
        path = artifact_path(folder, name)
        info = file_info(path)
        if not isinstance(item, dict) or (
            info.st_size != item.get("size") or info.st_mtime_ns != item.get("mtime_ns")
        ):
            raise ValueError(f"Preparation metadata changed: {path}")


def check_exl3_draft(recipe: Recipe, models: Path) -> Finding:
    """Check reusable conversion metadata independently of target downloads."""
    try:
        lock = read_json(recipe.directory / "config/models.lock.json")
        versions = read_json(recipe.runtime_directory / "container/versions.lock.json")
        prepared = recipe_prepared_root(
            models / recipe.data_subpath, recipe.runtime, recipe.runtime_directory.name
        )
        check_conversion(prepared, lock, versions)
    except (OSError, ValueError, KeyError, TypeError) as error:
        return Finding("Converted draft", "FAIL", str(error), code=failure_code(error))
    return Finding("Converted draft", "PASS", "Conversion metadata and files are present")


def check_configuration(recipe: Recipe) -> Finding:
    """Compare native port/model paths and Pi metadata with the recipe's locks."""
    try:
        folder = recipe.directory / "config"
        if recipe.adapter == "comfyui":
            checkpoint = load_checkpoint(recipe)
            graph = read_object(recipe.runtime_source / "workflows/smoke.json")
            if graph["1"]["inputs"]["ckpt_name"] != checkpoint.filename:
                raise ValueError("Smoke graph and checkpoint lock disagree")
            return Finding("Configuration", "PASS", "Smoke graph uses the locked checkpoint")
        if recipe.adapter == "radiance":
            render_radiance_settings(recipe.directory, port=recipe.port, context=recipe.context)
            return Finding("Configuration", "PASS", "Radiance uses the locked local model and port")
        if recipe.adapter not in {"strata", "tabbyapi"}:
            raise ValueError(f"Unsupported configuration adapter: {recipe.adapter}")
        lock = read_json(folder / "models.lock.json")
        root = Path("/models") / recipe.data_subpath
        if recipe.adapter == "strata":
            port, model = _strata_endpoints(folder, lock, root, recipe)
        else:
            try:
                import yaml
            except ImportError:
                return Finding(
                    "Configuration",
                    "WARN",
                    "TabbyAPI YAML check needs PyYAML; use the repository .venv Python "
                    "(see development setup).",
                    code="unavailable",
                )
            port, model = _tabby_endpoints(folder, lock, recipe, yaml)
        if port != recipe.port:
            raise ValueError("Native port differs from launch.json; align the container ports")
        if not (folder / "pi.models.json").exists():
            return Finding("Configuration", "PASS", "Model paths and API port agree")
        context_mismatch = _pi_metadata(folder, port, model, recipe)
        if context_mismatch is not None:
            return context_mismatch
        return Finding("Configuration", "PASS", "Model paths, API port, and Pi metadata agree")
    except (OSError, ValueError, KeyError, TypeError, IndexError) as error:
        code = failure_code(error)
        return Finding("Configuration", "FAIL", f"{error}. Review recipe configuration.", code=code)


def _strata_endpoints(
    folder: Path, lock: dict[str, Any], root: Path, recipe: Recipe
) -> tuple[int, str]:
    """Port and model ID strata is configured with, checked against the locked model paths."""
    native = read_json(folder / "strata.json")
    port, model = native["port"], native["model_name"]
    args = native["args"]
    if not isinstance(args, list):
        raise ValueError("strata.json args must be a list")
    files = {str(strata_weight_path(root, lock, item["path"])) for item in lock["files"]}
    for flag in ("--native", "--ple-gguf"):
        if args[args.index(flag) + 1] not in files:
            raise ValueError(f"{flag} is not a locked model path")
    prepared_paths = [("--pack", strata_pack_path(lock))]
    if recipe.draft == "on":
        prepared_paths.append(("--mtp", Path("mtp/rt")))
    for flag, suffix in prepared_paths:
        if args[args.index(flag) + 1] != str(root / suffix):
            raise ValueError(f"{flag} differs from the preparation directory")
    if native["tokenizer"] != str(root / strata_pack_path(lock) / "tokenizer"):
        raise ValueError("Tokenizer differs from the preparation directory")
    if recipe.vision == "cpu":
        vision = native.get("vision", {})
        if not isinstance(vision, dict):
            raise ValueError("strata.json vision must be an object")
        projector = lock.get("projector")
        if projector:
            if str(strata_weight_path(root, lock, projector["source"])) not in files:
                raise ValueError("Vision conversion source is not a locked model path")
            files = {str(root / "prepared" / projector["path"])}
        if vision.get("mmproj") not in files:
            raise ValueError("Vision projector is not a locked model path")
    return port, model


def _tabby_endpoints(
    folder: Path, lock: dict[str, Any], recipe: Recipe, yaml: ModuleType
) -> tuple[int, str]:
    """Port and model ID TabbyAPI is configured with, checked against the locked directories."""
    try:
        native = yaml.safe_load((folder / "tabby.yml").read_text())
    except yaml.YAMLError as error:
        raise ValueError(f"Invalid tabby.yml: {error}") from error
    port, model = native["network"]["port"], native["model"]["model_name"]
    locked_files(lock["target"])
    locked_files(lock["draft"])
    if model != lock["target"]["directory"]:
        raise ValueError("TabbyAPI model name differs from the locked target ID")
    if (
        recipe.draft == "on"
        and native["draft_model"]["draft_model_name"] != lock["conversion"]["directory"]
    ):
        raise ValueError("TabbyAPI draft name differs from the locked output name")
    return port, model


def _pi_metadata(folder: Path, port: int, model: str, recipe: Recipe) -> Finding | None:
    """Require a Pi provider to serve that model on that port; warn when the context differs."""
    providers = read_json(folder / "pi.models.json")["providers"]
    if not isinstance(providers, dict):
        raise ValueError("pi.models.json providers must be an object")
    matching = [
        item
        for provider in providers.values()
        if urlsplit(provider["baseUrl"]).port == port
        for item in provider["models"]
        if item["id"] == model
    ]
    if not matching:
        raise ValueError("Pi model ID or API port differs from the server")
    if any(item["contextWindow"] != recipe.context for item in matching):
        return Finding(
            "Configuration",
            "WARN",
            "Pi template context differs from the recipe default. The launcher syncs it at start.",
        )
    return None


def check_devices(devices: Path = Path("/dev")) -> Finding:
    """Inspect device nodes without executing GPU code."""
    try:
        nodes = [devices / "kfd", *sorted((devices / "dri").glob("renderD*"))]
        if len(nodes) < 2 or any(not stat.S_ISCHR(node.stat().st_mode) for node in nodes):
            raise ValueError("AMD character devices /dev/kfd and /dev/dri/renderD* are required")
        return Finding(
            "AMD devices", "PASS", "Device nodes present; launcher supplies their group IDs"
        )
    except (OSError, ValueError) as error:
        code = (
            "unavailable"
            if isinstance(error, OSError) and not isinstance(error, FileNotFoundError)
            else "missing"
        )
        return Finding(
            "AMD devices",
            "FAIL",
            f"{error}. Check the host AMD driver and device nodes.",
            code=code,
        )


def check_radiance_device() -> Finding:
    """Observe the unique gfx1201 device without initializing it."""
    try:
        device = radiance_device()
    except (OSError, ValueError) as error:
        return Finding("Radiance device", "FAIL", str(error), code=failure_code(error))
    return Finding(
        "Radiance device", "PASS", f"One gfx1201 device in KFD topology: {device.render}"
    )


def diagnose(recipe: Recipe, models: Path, *, devices: Path = Path("/dev")) -> list[Finding]:
    """Collect independent host and recipe checks without modifying files or running images."""
    docker = inspect_command(
        "Docker",
        ["version", "--format", "{{.Server.Version}}"],
        "Check the Docker service."
        + command_hint("If credentials expired, refresh them", ["llm-recipes", "authenticate"]),
    )
    findings = [docker]
    if docker.status == "PASS":
        findings.append(
            check_radiance_image(recipe)
            if recipe.adapter == "radiance"
            else inspect_command(
                "Image",
                ["image", "inspect", recipe.image, "--format", "{{.Id}}"],
                "Build the image using the runtime guide.",
            )
        )
    else:
        findings.append(Finding("Image", "SKIP", "Docker access is required"))
    findings.append(
        check_radiance_device() if recipe.adapter == "radiance" else check_devices(devices)
    )
    findings.extend([check_configuration(recipe), check_prepared(recipe, models)])
    return findings

#!/usr/bin/env python3
"""Build and test a runtime upgrade against locally installed model artifacts."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import subprocess
import sys
import tarfile
import urllib.parse
import urllib.request
from collections.abc import Collection, Iterable, Iterator
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import comfyui_smoke
import comfyui_upgrade
import model_smoke
import upgrade_strata as trials
from build_runtime import comfyui_build_fingerprint
from check_comfyui import load_checkpoint
from command_hints import command_hint
from doctor import check_configuration, check_prepared, read_json
from exl3_artifacts import locked_files as locked_exl3_files
from exllamav3_release import inspect_source_archive
from launcher import Recipe, discover_recipes
from lifecycle_locks import data_guard, require_data_root, trial_guard
from model_artifacts import artifact_path
from paths import data_home, runtime_prefix
from preparation_recovery import require_no_interrupted_jobs
from private_records import read_bounded_record
from recipe_ids import canonical_recipe_id
from trial_process import (
    StoppedTrialFailure,
    TrialPreflightRefusal,
    retain_trial_guards,
    run_trial_process,
    trial_sudo_interactive,
)
from upstream_release import IncompatibleRelease
from writer_intents import require_no_writer_intents

VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
HUB = "https://hub.docker.com/v2/repositories/"
TORCH_REPO = "rocm/pytorch"
REPOS = {"tabbyapi": "turboderp-org/exllamav3", "strata": "Niko1221/Strata"}
UPGRADE_RUNTIMES = ("comfyui", "exllamav3-tabbyapi", "strata")


@dataclass(frozen=True)
class BaseImage:
    repository: str
    tag: str
    digest: str
    rocm: str
    torch: str | None
    python: str | None


def read_upstream_json(url: str) -> object:
    try:
        with urllib.request.urlopen(url, timeout=30) as response:
            result = json.load(response)
    except (OSError, ValueError) as error:
        raise ValueError(f"Cannot read release metadata from {url}: {error}") from error
    return result


def json_url(url: str) -> dict[str, Any]:
    result = read_upstream_json(url)
    if not isinstance(result, dict):
        raise ValueError(f"Expected a JSON object from {url}")
    return result


def registry_tags(repository: str, search: str) -> Iterator[dict[str, Any]]:
    endpoint = f"{HUB}{repository}/tags"
    url = endpoint + "?" + urllib.parse.urlencode({"page_size": 100, "name": search})
    while url:
        page = json_url(url)
        yield from page["results"]
        url = page.get("next") or ""
        if url and url.partition("?")[0].rstrip("/") != endpoint:
            raise ValueError(f"Unexpected registry pagination URL: {url}")


def select_image(
    tags: Iterable[dict[str, Any]], python: str | None, rocm: str | None, pytorch: str | None
) -> BaseImage:
    if python is None and pytorch is not None:
        raise ValueError("--pytorch applies only to ExLlamaV3")
    if python:
        pattern = rf"rocm({VERSION})_ubuntu24\.04_py{re.escape(python)}_pytorch_release_({VERSION})"
    else:
        pattern = rf"({VERSION})-full"
    choices = []
    for tag in tags:
        name = tag["name"]
        match = re.fullmatch(pattern, name)
        if not match:
            continue
        digests = {
            i.get("digest")
            for i in tag["images"]
            if i.get("architecture") == "amd64" and i.get("os") == "linux"
        }
        if not digests:
            continue
        if len(digests) != 1 or not re.fullmatch(
            r"sha256:[0-9a-f]{64}", (digest := digests.pop()) or ""
        ):
            raise ValueError(f"Ambiguous or invalid Linux/amd64 manifest for {name}")
        choices.append(
            BaseImage(
                TORCH_REPO if python else trials.BASE,
                name,
                digest,
                match[1],
                match[2] if python else None,
                python,
            )
        )
    matches = [
        c for c in choices if (not rocm or c.rocm == rocm) and (not pytorch or c.torch == pytorch)
    ]
    if not matches:
        available = ", ".join(sorted(c.tag for c in choices)) or "none"
        raise ValueError(f"No matching stable Linux/amd64 AMD image. Available tags: {available}")
    return max(
        matches,
        key=lambda c: (
            tuple(map(int, c.rocm.split("."))),
            tuple(map(int, (c.torch or "0").split("."))),
        ),
    )


def resolve(
    recipe: Recipe,
    release: str | None,
    rocm: str | None,
    pytorch: str | None,
    requirements: dict[str, dict[str, Any]] | None = None,
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, str]]:
    if recipe.adapter == "strata" and requirements is None:
        model = read_json(recipe.directory / "config/models.lock.json")
        requirements = {recipe.name: model["mtp"]}
    return resolve_runtime(
        trials.ROOT,
        recipe.runtime_source.name,
        recipe.runtime_directory,
        recipe.adapter,
        recipe.image,
        release,
        rocm,
        pytorch,
        requirements or {},
    )


def stable_release_tags(adapter: str) -> tuple[str, ...]:
    """Return stable release tags in descending numeric version order."""
    repo = comfyui_upgrade.REPOSITORY if adapter == "comfyui" else REPOS[adapter]
    tags = set()
    page = 1
    while True:
        rows = read_upstream_json(
            f"https://api.github.com/repos/{repo}/releases?per_page=100&page={page}"
        )
        if not isinstance(rows, list) or len(rows) > 100:
            raise ValueError(f"Invalid release list from {repo}")
        for row in rows:
            if (
                not isinstance(row, dict)
                or not isinstance(tag := row.get("tag_name"), str)
                or type(row.get("draft")) is not bool
                or type(row.get("prerelease")) is not bool
            ):
                raise ValueError(f"Invalid release metadata from {repo}")
            if not row["draft"] and not row["prerelease"] and re.fullmatch("v" + VERSION, tag):
                tags.add(tag)
        if len(rows) < 100:
            break
        page += 1
    return tuple(sorted(tags, key=lambda tag: tuple(map(int, tag[1:].split("."))), reverse=True))


def resolve_latest_runtime(
    root: Path,
    runtime: str,
    pins: Path,
    adapter: str,
    image: str,
    rocm: str | None,
    pytorch: str | None,
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, str], tuple[str, ...]]:
    """Fall back only when the resolver proves an upstream release incompatible."""
    if adapter == "comfyui" and (rocm is not None or pytorch not in (None, "current")):
        raise ValueError("ComfyUI keeps its pinned AMD image; omit --rocm and --pytorch")
    if adapter == "strata" and pytorch is not None:
        raise ValueError("--pytorch applies only to ExLlamaV3")
    for value in (rocm, None if pytorch == "current" else pytorch):
        if value is not None and not re.fullmatch(VERSION, value):
            raise ValueError(f"Expected a stable X.Y.Z version, got {value!r}")
    rejected = []
    for tag in stable_release_tags(adapter):
        try:
            key, lock, descriptor, dependencies = resolve_runtime(
                root,
                runtime,
                pins,
                adapter,
                image,
                tag,
                rocm,
                pytorch,
                {},
            )
        except IncompatibleRelease as error:
            rejected.append(f"{tag}: {error}")
            continue
        return key, lock, descriptor, dependencies, tuple(rejected)
    detail = "; ".join(rejected) or "no stable releases"
    raise ValueError(f"No compatible {runtime} release: {detail}")


def resolve_runtime(
    root: Path,
    runtime: str,
    pins: Path,
    adapter: str,
    image: str,
    release: str | None,
    rocm: str | None,
    pytorch: str | None,
    requirements: dict[str, dict[str, Any]],
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, str]]:
    """Resolve a release against explicit build pins; model constraints are optional."""
    if adapter == "comfyui":
        return resolve_comfyui(root, pins, image, release, rocm, pytorch)
    repo = REPOS[adapter]
    lock = read_json(pins / "container/versions.lock.json")
    descriptor = read_json(pins / "runtime.json")
    python = lock["python_version"] if adapter == "tabbyapi" else None
    if pytorch is not None and not python:
        raise ValueError("--pytorch applies only to ExLlamaV3")
    if pytorch == "current":
        pytorch = lock["torch_version"].split("+")[0]
    for value in (rocm, pytorch):
        if value and not re.fullmatch(VERSION, value):
            raise ValueError(f"Expected a stable X.Y.Z version, got {value!r}")
    if release is None:
        release = str(json_url(f"https://api.github.com/repos/{repo}/releases/latest")["tag_name"])
    if not re.fullmatch("v" + VERSION, release):
        raise ValueError(f"Expected a stable release tag such as v1.6.7, got {release!r}")
    # Ask for the supported image family, including alternatives for an unavailable override.
    search = f"ubuntu24.04_py{python}_pytorch_release_" if python else "-full"
    base = select_image(
        registry_tags(TORCH_REPO if python else trials.BASE, search), python, rocm, pytorch
    )
    lock.update(
        base_tag=base.tag,
        base_image=f"{base.repository}@{base.digest}",
        build_inputs_sha256=trials.build_fingerprint(root, runtime),
    )
    if adapter == "strata":
        revision, checksum, engine = trials.release(
            release, requirements, lock.get("engine_options", {})
        )
        lock.update(layout="engine-terminal")
        lock["sources"]["strata"].update(revision=revision, sha256=checksum)
    else:
        revision = trials.resolve_revision(f"https://github.com/{repo}.git", release)
        url = f"https://codeload.github.com/{repo}/tar.gz/{revision}"
        if base.python is None or base.torch is None:
            raise ValueError("An ExLlamaV3 base image must pin Python and Torch")
        checksum = inspect_source_archive(url, base.python, base.torch)
        engine = release.removeprefix("v")
        lock["sources"]["exllamav3"].update(revision=revision, archive_sha256=checksum)
        lock["torch_version"] = f"{base.torch}+rocm{base.rocm}"
    identity = hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest()[:12]
    key = f"{release}-rocm{base.rocm}"
    if base.torch:
        key += f"-torch{base.torch}"
    key += f"-{identity}"
    descriptor.update(
        engine_source_version=release,
        engine_version=engine,
        image=image.rsplit(":", 1)[0] + ":" + key,
    )
    return key, lock, descriptor, {}


def resolve_comfyui(
    root: Path, pins: Path, image: str, release: str | None, rocm: str | None, pytorch: str | None
) -> tuple[str, dict[str, Any], dict[str, Any], dict[str, str]]:
    if rocm is not None or pytorch not in (None, "current"):
        raise ValueError("ComfyUI keeps its pinned AMD image; omit --rocm and --pytorch")
    repo = comfyui_upgrade.REPOSITORY
    if release is None:
        release = str(json_url(f"https://api.github.com/repos/{repo}/releases/latest")["tag_name"])
    if not re.fullmatch("v" + VERSION, release):
        raise ValueError(f"Expected a stable ComfyUI release tag, got {release!r}")
    selected = pins / "container"
    shared = root / "runtimes/comfyui/container"
    lock = read_json(selected / "versions.lock.json")
    descriptor = read_json(pins / "runtime.json")
    revision = trials.resolve_revision(f"https://github.com/{repo}.git", release)
    checksum, upstream = comfyui_upgrade.source_requirements(revision)
    deps, resolver = comfyui_upgrade.resolve_dependencies(
        upstream, selected, shared, lock["requirements_sha256"], lock["python_version"]
    )
    lock.update(
        comfyui_version=release[1:],
        requirements_sha256=hashlib.sha256(deps["requirements.lock"].encode()).hexdigest(),
        requirements_input_sha256=hashlib.sha256(deps["requirements.in"].encode()).hexdigest(),
        build_inputs_sha256=comfyui_build_fingerprint(shared),
    )
    if resolver is not None:
        lock["requirements_resolver"] = resolver
    lock["sources"]["ComfyUI"].update(revision=revision, archive_sha256=checksum)
    torch, _, rocm_build = lock["torch_version"].partition("+")
    identity = hashlib.sha256(json.dumps(lock, sort_keys=True).encode()).hexdigest()[:12]
    key = f"{release}-{rocm_build}-torch{torch}-{identity}"
    descriptor.update(
        engine_source_version=release,
        engine_version=release[1:],
        image=image.rsplit(":", 1)[0] + ":" + key,
    )
    return key, lock, descriptor, deps


def preparation_commands(recipe: Recipe, models: Path) -> list[list[str]]:
    scripts = recipe.runtime_source / "scripts"
    if recipe.adapter == "strata":
        return [
            [
                sys.executable,
                str(scripts / "prepare_models.py"),
                "--recipe",
                str(recipe.directory),
                "--models",
                str(models),
            ]
        ]
    launch = recipe.directory.parents[1] / "scripts/launch.py"
    return [
        [
            sys.executable,
            str(launch),
            "prepare",
            recipe.name,
            "--models",
            str(models),
            "--draft",
            recipe.draft,
            "--dry-run",
        ]
    ]


def prepare_models(
    recipe: Recipe,
    models: Path,
    donor: str,
    image_id: str,
    *,
    allow_copy: bool,
    verify: bool,
    data_descriptor: int | None = None,
    data_identity: tuple[int, int] | None = None,
    prefix: Path | None = None,
    candidate_batch: bool = False,
) -> None:
    commands = preparation_commands(recipe, models)
    options = ["--donor", donor]
    if allow_copy:
        options.append("--allow-copy")
    if verify:
        options.append("--verify")
    if recipe.adapter == "strata":
        command = [*commands[0], "--local-only", "--runtime-image", image_id, *options]
    else:
        wrapper = recipe.runtime_source / "scripts/prepare-models.sh"
        command = [
            "bash",
            str(wrapper),
            str(recipe.directory),
            "upgrade-local",
            str(models),
            *options,
        ]
        if recipe.draft == "off":
            command.append("--no-draft")
    if not trial_sudo_interactive():
        command.append("--non-interactive")
    environment = {
        **os.environ,
        "LLM_RECIPES_RUNTIME_IMAGE": image_id,
        "LLM_RECIPES_PYTHON": sys.executable,
    }
    if data_descriptor is not None and data_identity is not None and prefix is not None:
        require_data_root(models, data_identity)
        environment["LLM_RECIPES_TRIAL_DATA_GUARD"] = ":".join(
            str(value) for value in (data_descriptor, *data_identity)
        )
        environment["LLM_RECIPES_RUNTIME"] = str(prefix)
    try:
        if data_descriptor is None:
            run_trial_process(command, env=environment)
        else:
            run_trial_process(command, env=environment, child_fds=(data_descriptor,))
    except subprocess.CalledProcessError as error:
        if candidate_batch:
            # A returned direct writer is safe to retry only after it retired its intent.
            if data_identity is None or data_descriptor is None:
                raise ValueError(
                    "Candidate model preparation requires a retained data guard"
                ) from error
            require_data_root(models, data_identity)
            require_no_writer_intents(models)
            raise StoppedTrialFailure(
                f"{recipe.name}: candidate model preparation failed"
            ) from error
        raise ValueError(_preparation_hint(recipe, models, error)) from error
    except (OSError, ValueError) as error:
        raise ValueError(_preparation_hint(recipe, models, error)) from error
    try:
        finding = check_prepared(recipe, models)
        if finding.status != "PASS":
            if candidate_batch:
                raise StoppedTrialFailure(finding.detail)
            raise ValueError(finding.detail)
    except StoppedTrialFailure:
        raise
    except (OSError, ValueError, subprocess.CalledProcessError) as error:
        raise ValueError(_preparation_hint(recipe, models, error)) from error


def _preparation_hint(recipe: Recipe, models: Path, error: Exception) -> str:
    return command_hint(
        f"{recipe.name}: {error}\nFor missing or damaged inputs, explicitly prepare them",
        ["llm-recipes", "prepare", recipe.name, "--models", str(models)],
        stream=sys.stderr,
    )


def select_recipes(
    runtime: str, subject: str, catalog: dict[str, Recipe], models: Path
) -> list[Recipe]:
    installed = discover_recipes(runtime_prefix() / "app/recipes")
    if subject in catalog:
        return [installed.get(subject, catalog[subject])]
    selected = []
    for name, default in catalog.items():
        if default.runtime_source.name != runtime:
            continue
        recipe = installed.get(name, default)
        root = models / recipe.data_subpath
        if recipe.adapter == "comfyui":
            if load_checkpoint(recipe).path(models).is_file():
                selected.append(recipe)
            continue
        if recipe.adapter == "tabbyapi":
            present = check_prepared(replace(recipe, draft="off"), models).status == "PASS"
        else:
            present = any(
                path.is_file() and path.resolve() == path
                for path in artifact_path(root, "prepared").glob("*/prepared.json")
            )
        if present:
            selected.append(recipe)
    if not selected:
        raise ValueError(f"No local {runtime} model installations under {models}")
    return selected


def grouped_inputs(recipes: list[Recipe], pytorch: str | None) -> list[list[Recipe]]:
    groups: dict[str, list[Recipe]] = {}
    for recipe in recipes:
        lock = read_json(recipe.runtime_directory / "container/versions.lock.json")
        if recipe.adapter == "comfyui":
            # The retained AMD tuple and prior overlay both affect resolution.
            lock.pop("build_inputs_sha256", None)
            lock.pop("comfyui_version", None)
            lock["sources"].pop("ComfyUI")
            groups.setdefault(json.dumps(lock, sort_keys=True), []).append(recipe)
            continue
        for field in ("base_tag", "base_image", "build_inputs_sha256", "layout"):
            lock.pop(field, None)
        lock["sources"].pop(recipe.engine)
        if pytorch != "current":
            lock.pop("torch_version", None)
        else:
            lock["torch_version"] = lock["torch_version"].partition("+")[0]
        groups.setdefault(json.dumps(lock, sort_keys=True), []).append(recipe)
    return list(groups.values())


def run(subject: str, runtime: str, catalog: dict[str, Recipe], args: argparse.Namespace) -> None:
    models = data_home().resolve()
    pins = Path("runtimes") / runtime / "releases"
    key = args.resume or args.adopt or args.delete
    if key:
        if not re.fullmatch(r"v[0-9][A-Za-z0-9.-]{0,126}", key):
            raise ValueError("Invalid candidate key")
        if any(v is not None for v in (args.release, args.rocm, args.pytorch)):
            raise ValueError("An existing candidate already has locked versions")
        record = trials.trial_record(key, runtime)
        if not record.exists():
            if (
                args.delete
                and not trials.ROOT.with_name(f"{trials.ROOT.name}-{runtime}-{key}").exists()
            ):
                return
            raise ValueError(f"No saved {runtime} trial for {key}")
        state = read_json(record)
        if "build_attachment" in state:
            raise ValueError("Use llm-recipes runtime-trial with the original attachment scope")
        files = state["files"]
        if subject in catalog and subject not in trials.trial_names(files):
            raise ValueError(f"{subject} is not part of trial {key}")
        if args.adopt:
            trials.manage(
                key,
                False,
                runtime,
                verify_adoption=lambda current, image: check_adoption(subject, key, current, image),
                recipe_name=subject if subject in catalog else None,
            )
            return
        if args.delete:
            trials.manage(key, True, runtime, recipe_name=subject if subject in catalog else None)
            return
        stage_trial(
            subject,
            runtime,
            key,
            files[str(pins / key / "container/versions.lock.json")],
            files[str(pins / key / "runtime.json")],
            [],
            models,
        )
        if not args.prepare_only:
            run_staged_trials(subject, runtime, (key,), models, args)
        return

    if runtime == "strata" and args.pytorch is not None:
        raise ValueError("--pytorch applies only to ExLlamaV3")
    recipes = select_recipes(runtime, subject, catalog, models)
    locks = {recipe.name: validated_model_lock(recipe) for recipe in recipes}
    candidates: dict[str, tuple[dict[str, Any], dict[str, Any], list[Recipe], dict[str, str]]] = {}
    for group in grouped_inputs(recipes, args.pytorch):
        anchor = group[0]
        requirements = (
            {recipe.name: locks[recipe.name]["mtp"] for recipe in group}
            if runtime == "strata"
            else None
        )
        key, lock, descriptor, deps = resolve(
            anchor, args.release, args.rocm, args.pytorch, requirements
        )
        _, _, names, _ = candidates.setdefault(key, (lock, descriptor, [], deps))
        names.extend(group)
    for key, (lock, descriptor, group, deps) in candidates.items():
        stage_trial(subject, runtime, key, lock, descriptor, group, models, deps=deps)
    if not args.prepare_only:
        run_staged_trials(subject, runtime, candidates, models, args)


def validated_model_lock(recipe: Recipe) -> dict[str, Any]:
    path = recipe.directory / "config/models.lock.json"
    lock = read_json(path)
    try:
        if recipe.adapter == "strata":
            validate_strata_lock(lock)
        elif recipe.adapter == "comfyui":
            load_checkpoint(recipe)
        else:
            validate_exl3_lock(lock)
    except (ValueError, KeyError, TypeError) as error:
        raise ValueError(f"{recipe.name}: invalid {path}: {error}") from error
    finding = check_configuration(recipe)
    if finding.status == "FAIL":
        raise ValueError(f"{recipe.name}: {finding.detail}")
    return lock


def local_name(name: str, *, flat: bool = False) -> str:
    path = Path(name)
    if (
        not path.parts
        or path.is_absolute()
        or ".." in path.parts
        or (flat and len(path.parts) != 1)
    ):
        raise ValueError(f"Expected a local artifact path, got {name!r}")
    return path.as_posix()


def validate_strata_lock(lock: dict[str, Any]) -> None:
    def checked_spec(file: dict[str, Any]) -> str:
        if type(file["size_bytes"]) is not int or file["size_bytes"] <= 0:
            raise ValueError(f"Invalid byte size for {file['path']}")
        if not re.fullmatch(r"[a-f0-9]{64}", file["sha256"]):
            raise ValueError(f"Invalid SHA-256 for {file['path']}")
        return local_name(file["path"])

    files = [checked_spec(item) for item in lock["files"]]
    if len(set(files)) != len(files) or not any(
        re.search(r"-00001-of-\d{5}\.gguf$", x) for x in files
    ):
        raise ValueError("Expected unique files and a first target shard")
    if not re.fullmatch(r"[a-f0-9]{40}", lock["mtp"]["revision"]):
        raise ValueError("Expected a pinned MTP revision")
    local_name(lock["mtp"]["draft_vocabulary"], flat=True)
    if lock.get("projector"):
        projector = lock["projector"]
        checked_spec(projector)
        if local_name(projector["source"], flat=True) not in files:
            raise ValueError("Projector conversion source is not locked")


def validate_exl3_lock(lock: dict[str, Any]) -> None:
    dirs = []
    for spec in (lock["target"], lock["draft"]):
        dirs.append(local_name(spec["directory"], flat=True))
        locked_exl3_files(spec)
    conversion = lock["conversion"]
    dirs.extend(
        local_name(conversion[field], flat=True) for field in ("directory", "work_directory")
    )
    if len(dirs) != len(set(dirs)):
        raise ValueError("Target, draft, conversion and work directories must differ")
    arguments = conversion["arguments"]
    if (
        not isinstance(arguments, list)
        or not arguments
        or not all(isinstance(arg, str) for arg in arguments)
    ):
        raise ValueError("Expected locked draft conversion arguments")


def check_adoption(
    subject: str,
    key: str,
    state: dict[str, Any],
    image: str,
    *,
    verified_image: str | None = None,
    resume: list[str] | None = None,
) -> None:
    resume = resume or trial_command(subject, "resume", key)
    if not state.get("image_id"):
        raise ValueError(
            command_hint(
                "Build and smoke-test the candidate before adopting",
                resume,
                stream=sys.stderr,
            )
        )
    current_id = verified_image or trials.docker_query(
        "image", "inspect", "--format", "{{.Id}}", image
    )
    if current_id != state["image_id"]:
        raise ValueError(
            command_hint(
                "Verify the changed candidate image before adopting",
                resume,
                stream=sys.stderr,
            )
        )
    try:
        check_model_smoke_evidence(key, state, current_id)
    except (OSError, ValueError) as error:
        raise ValueError(command_hint(f"{error}", resume, stream=sys.stderr)) from error


def check_model_smoke_evidence(
    key: str, state: dict[str, Any], image_id: str, *, observation_prefix: Path | None = None
) -> None:
    """Check recorded acceptance; observation mode never hashes model payloads."""
    candidate = Path(state["candidate"])
    for name, lock in state.get("model_locks", {}).items():
        path = candidate / trials.manifest_path(name).with_name("models.lock.json")
        if read_json(path) != lock:
            raise ValueError(f"{name}: model lock differs from the saved trial")
    report = state.get("model_smoke")
    if isinstance(report, dict) and report.get("image_id") == image_id:
        names = trials.trial_names(state["files"])
        selected = {
            name: discover_recipes(
                candidate / "recipes",
                local=False,
                name=name,
                bounded=observation_prefix is not None,
            )[name]
            for name in names
        }
        models = Path(state["models"])
        is_comfyui = all(selected[name].adapter == "comfyui" for name in names)
        if is_comfyui:
            fingerprints = {
                name: (
                    comfyui_smoke.fingerprint(selected[name], models)
                    if observation_prefix is None
                    else comfyui_smoke.fingerprint(
                        selected[name], models, checkpoint_prefix=observation_prefix
                    )
                )
                for name in names
            }
            verify_comfyui_receipts(models, key, image_id, fingerprints, report.get("receipts"))
        else:
            fingerprints = {}
            for name in names:
                recipe = selected[name]
                if observation_prefix is not None:
                    found = check_prepared(recipe, models, recorded_metadata=True)
                    if found.status != "PASS":
                        raise ValueError(found.detail)
                fingerprints[name] = (
                    model_smoke.fingerprint(recipe, models, source_checked=True)
                    if observation_prefix is not None and recipe.adapter == "tabbyapi"
                    else model_smoke.fingerprint(recipe, models)
                )
        if fingerprints == report.get("recipes"):
            return
    raise ValueError("Run the model smoke test for every trial recipe")


def verify_comfyui_receipts(
    models: Path, key: str, image_id: str, fingerprints: dict[str, str], receipts: object
) -> None:
    if not isinstance(receipts, dict) or set(receipts) != set(fingerprints):
        raise ValueError("Missing ComfyUI acceptance receipts")
    for name, fingerprint in fingerprints.items():
        saved = receipts[name]
        root = models / "comfyui-trials" / key / name
        relative = Path(saved["path"]).relative_to(root)
        if len(relative.parts) != 2 or relative.name != "acceptance.json":
            raise ValueError(f"{name}: invalid acceptance receipt location")
        contents = read_bounded_record(artifact_path(root, relative.as_posix()))
        if hashlib.sha256(contents).hexdigest() != saved["sha256"]:
            raise ValueError(f"{name}: modified acceptance receipt")
        try:
            receipt = json.loads(contents)
        except ValueError as error:
            raise ValueError(f"{name}: invalid acceptance receipt JSON") from error
        if (
            not isinstance(receipt, dict)
            or receipt.get("image_id") != image_id
            or receipt.get("inputs_sha256") != fingerprint
            or receipt.get("recreation_verified") is not True
        ):
            raise ValueError(f"{name}: acceptance receipt does not match the candidate")


def stage_trial(
    subject: str,
    runtime: str,
    key: str,
    lock: dict[str, Any],
    descriptor: dict[str, Any],
    recipes: list[Recipe],
    models: Path,
    *,
    deps: dict[str, str] | None = None,
) -> None:
    root = trials.ROOT
    pins = Path("runtimes") / runtime / "releases" / key
    record = trials.trial_record(key, runtime)
    state = read_json(record) if record.exists() else {}
    if "build_attachment" in state:
        raise ValueError("Use llm-recipes runtime-trial with the original attachment scope")
    generated = dict(state.get("files", {}))
    donor_keys: dict[str, str] = dict(state.get("donors", {}))
    model_locks: dict[str, Any] = dict(state.get("model_locks", {}))
    for recipe in recipes:
        manifest = trials.manifest_path(recipe.name)
        if str(manifest) not in generated:
            if state.get("previous"):
                raise ValueError(
                    "The trial has been adopted; publish or roll it back before extending it"
                )
            settings = read_json(recipe.directory / "config/launch.json")
            settings["runtime"] = f"{runtime}/releases/{key}"
            generated[str(manifest)] = settings
        donor_keys.setdefault(
            recipe.name, Path(recipe.runtime).name if "/" in recipe.runtime else "base"
        )
        model_locks.setdefault(recipe.name, read_json(recipe.directory / "config/models.lock.json"))
    generated[str(pins / "runtime.json")] = descriptor
    generated[str(pins / "container/versions.lock.json")] = lock
    names = trials.trial_names(generated)
    allowed = trials.expected_trial_files(pins, names)
    for name, text in (deps or {}).items():
        if name not in comfyui_upgrade.DEPENDENCY_FILES or runtime != "comfyui":
            raise ValueError(f"Unexpected dependency file in trial: {name}")
        generated[str(pins / "container" / name)] = text
    if not names or set(generated) != allowed:
        raise ValueError(f"Unexpected files in trial record {record}")
    candidate = trials.worktree(root, key, tuple(names), runtime, update_reference=False)
    if runtime == "comfyui" and not (candidate / "scripts/comfyui_smoke.py").is_file():
        raise ValueError("The trial checkout needs a commit that includes ComfyUI upgrade support")
    fingerprint = (
        comfyui_build_fingerprint(candidate / "runtimes/comfyui/container")
        if runtime == "comfyui"
        else trials.build_fingerprint(candidate, runtime)
    )
    if fingerprint != lock["build_inputs_sha256"]:
        raise ValueError("Candidate Docker build inputs differ from the resolved lock")
    trials.stage_files(
        record,
        state,
        generated,
        candidate,
        models,
        names,
        metadata={"donors": donor_keys, "model_locks": model_locks},
    )
    selected = discover_recipes(candidate / "recipes", local=False)
    for name in names:
        if (model_lock := validated_model_lock(selected[name])) != model_locks.get(
            name, model_lock
        ):
            raise ValueError(f"{name}: model lock differs from the saved trial")
    base = lock["base_image"]
    if "base_tag" in lock:
        base = f"{lock['base_tag']} ({base})"
    print(f"Candidate: {key}\nCheckout: {candidate}\nBase: {base}")
    print(f"Image: {descriptor['image']}\nRecipes: {', '.join(names)}")
    for source, pin in lock["sources"].items():
        print(f"{source}: {pin['revision']}")
    print(
        command_hint(
            "Resume this trial with its exact pins",
            trial_command(subject, "resume", key),
            stream=sys.stdout,
        ),
        flush=True,
    )


def run_trial(
    runtime: str,
    key: str,
    models: Path,
    args: argparse.Namespace,
    *,
    record: Path | None = None,
    prefix: Path | None = None,
    immutable_id: str | None = None,
    data_descriptor: int | None = None,
    data_identity: tuple[int, int] | None = None,
) -> None:
    def check_root() -> None:
        if data_identity is not None:
            require_data_root(models, data_identity)

    check_root()
    record = record or trials.trial_record(key, runtime)
    prefix = prefix or runtime_prefix().expanduser().resolve()
    state = read_json(record)
    if not args.image_only and "model_smoke" in state:
        del state["model_smoke"]
        trials.save(record, state)
    files = state["files"]
    pins = Path("runtimes") / runtime / "releases" / key
    lock = trials.trial_json(files[str(pins / "container/versions.lock.json")])
    descriptor = trials.trial_json(files[str(pins / "runtime.json")])
    candidate = Path(state["candidate"])
    names = trials.trial_names(files)
    candidate_batch = getattr(args, "candidate_batch", False)
    selected = discover_recipes(
        candidate / "recipes",
        local=False,
        name=names[0] if candidate_batch else None,
    )
    donor_keys = state.get("donors", {})
    model_locks = state.get("model_locks", {})
    if runtime == "comfyui" and not args.image_only:
        try:
            comfyui_smoke.check_gpu_idle(lock["gpu_arch"])
        except (ValueError, OSError) as error:
            raise TrialPreflightRefusal(str(error)) from error
    if immutable_id is None:
        image_id = trials.build_or_check(
            candidate, descriptor["image"], lock, args.max_jobs, runtime
        )
    else:
        image_id = immutable_id
        trials.check_candidate_image(image_id, lock, candidate / pins, runtime)
    container_python = trials.docker_query(
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--entrypoint",
        "python3",
        image_id,
        "--version",
    )
    print(f"Verified image: {image_id} ({container_python})", flush=True)
    check_root()
    if state.get("image_id") != image_id:
        state.pop("model_smoke", None)
    state.update(image_id=image_id, container_python=container_python)
    trials.save(record, state)
    if args.image_only:
        return
    if runtime == "comfyui":
        with data_guard(models, exclusive=data_descriptor is not None, inherited=data_descriptor):
            check_root()
            require_no_interrupted_jobs(prefix, models)
            verify_comfyui_trial(record, state, selected, names, models, image_id, key)
        return
    failures = []
    for name in names:
        recipe = selected[name]
        try:
            if (
                name not in model_locks
                and not args.verify
                and check_prepared(recipe, models).status == "PASS"
            ):
                print(f"{name}: reusing the existing trial preparation")
            else:
                check_root()
                prepare_models(
                    recipe,
                    models,
                    donor_keys.get(name, "base"),
                    image_id,
                    allow_copy=args.allow_copy,
                    verify=args.verify,
                    data_descriptor=data_descriptor,
                    data_identity=data_identity,
                    prefix=prefix,
                    candidate_batch=candidate_batch,
                )
        except StoppedTrialFailure:
            raise
        except ValueError as error:
            failures.append(str(error))
    if failures:
        raise ValueError("\n\n".join(failures))

    fingerprints: dict[str, str] = {}
    for index, name in enumerate(names, 1):
        recipe = selected[name]
        logs = models / "logs" / f"model-smoke-{runtime}-{key}" / name
        print(f"Model smoke [{index}/{len(names)}]: {name}", flush=True)
        with data_guard(models, exclusive=data_descriptor is not None, inherited=data_descriptor):
            check_root()
            require_no_interrupted_jobs(prefix, models)
            before = model_smoke.fingerprint(recipe, models)
            model_smoke.run(recipe, models, image_id, logs)
            if model_smoke.fingerprint(recipe, models) != before:
                raise ValueError(f"{name}: model smoke inputs changed while the server was running")
        fingerprints[name] = before
        print(f"{name}: model smoke PASS", flush=True)
    check_root()
    state["model_smoke"] = {"image_id": image_id, "recipes": fingerprints}
    trials.save(record, state)
    print(f"Model smoke test: PASS ({len(names)}/{len(names)} recipes)", flush=True)


def verify_comfyui_trial(
    record: Path,
    state: dict[str, Any],
    selected: dict[str, Recipe],
    names: list[str],
    models: Path,
    image_id: str,
    key: str,
) -> None:
    fingerprints = {}
    receipts = {}
    for name in names:
        recipe = selected[name]
        before = comfyui_smoke.fingerprint(recipe, models)
        receipt = comfyui_smoke.run(recipe, models, image_id, key, inputs_sha256=before)
        if comfyui_smoke.fingerprint(recipe, models) != before:
            raise ValueError(f"{name}: ComfyUI smoke inputs changed during verification")
        fingerprints[name] = before
        receipts[name] = {
            "path": str(receipt),
            "sha256": hashlib.sha256(receipt.read_bytes()).hexdigest(),
        }
        print(f"{name}: generation and persistence verified. Receipt: {receipt}", flush=True)
    state["model_smoke"] = {"image_id": image_id, "recipes": fingerprints, "receipts": receipts}
    trials.save(record, state)


def trial_command(subject: str, action: str, key: str) -> list[str]:
    return ["python3", str(trials.ROOT / "scripts/upgrade_runtime.py"), subject, f"--{action}", key]


def print_trial_action(
    label: str, subject: str, action: str, key: str, *, error: bool = False
) -> None:
    stream = sys.stderr if error else sys.stdout
    print(command_hint(label, trial_command(subject, action, key), stream=stream), file=stream)


def run_staged_trials(
    subject: str, runtime: str, keys: Collection[str], models: Path, args: argparse.Namespace
) -> None:
    for key in keys:
        try:
            run_trial(runtime, key, models, args)
        except OSError, ValueError, subprocess.CalledProcessError, KeyboardInterrupt:
            print_trial_action("Resume this trial", subject, "resume", key, error=True)
            print_trial_action("Discard this trial", subject, "delete", key, error=True)
            raise
    if args.image_only:
        return
    for key in keys:
        print_trial_action("Adopt the verified trial", subject, "adopt", key)
        print_trial_action("Discard the trial without adopting", subject, "delete", key)
        if runtime == "comfyui":
            continue
        state = read_json(trials.trial_record(key, runtime))
        script = Path(state["candidate"]) / "scripts/run_baseline.py"
        for name in trials.trial_names(state["files"]):
            print(
                command_hint(
                    f"Optional baseline for {name}",
                    [
                        "python3",
                        str(script),
                        "run",
                        name,
                        "--models",
                        str(models),
                        "--runtime-image",
                        state["image_id"],
                    ],
                    stream=sys.stdout,
                )
            )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "subject", help="Runtime ID (comfyui, strata or exllamav3-tabbyapi) or one recipe ID"
    )
    parser.add_argument("--release", help="Upstream engine tag (default: latest stable release)")
    parser.add_argument("--rocm", help="Exact ROCm X.Y.Z (default: newest compatible stable image)")
    parser.add_argument(
        "--pytorch", help="ExLlamaV3: exact X.Y.Z or current; ComfyUI: current only"
    )
    parser.add_argument("--max-jobs", type=int, default=4)
    parser.add_argument(
        "--allow-copy",
        action="store_true",
        help="Allow copying payloads if links and reflinks are unavailable",
    )
    parser.add_argument("--verify", action="store_true", help="Rehash reusable artifacts")
    parser.add_argument(
        "--confirm-model-load",
        action="store_true",
        help=argparse.SUPPRESS,
    )
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--resume", metavar="KEY", help="Reuse a trial's saved pins without resolving versions"
    )
    modes.add_argument(
        "--adopt",
        metavar="KEY",
        help="Select the verified trial runtime for the requested recipe or runtime group",
    )
    modes.add_argument(
        "--delete",
        metavar="KEY",
        help="Roll back a recipe or discard a trial with runtime-family scope",
    )
    stages = parser.add_mutually_exclusive_group()
    stages.add_argument(
        "--prepare-only",
        action="store_true",
        help="Write pins and checkout; skip Docker and models",
    )
    stages.add_argument(
        "--image-only",
        action="store_true",
        help="Build and GPU-check the image; skip model preparation",
    )
    args = parser.parse_args(argv)
    args.subject = canonical_recipe_id(args.subject)
    if args.max_jobs < 1 or (
        (args.adopt or args.delete) and (args.image_only or args.prepare_only)
    ):
        parser.error("Invalid build options for the requested operation")
    try:
        catalog = discover_recipes(trials.ROOT / "recipes", local=False)
        if args.subject in catalog:
            runtime = catalog[args.subject].runtime_source.name
        elif args.subject in UPGRADE_RUNTIMES:
            runtime = args.subject
        else:
            raise ValueError(f"Unknown runtime or container recipe: {args.subject}")
        if runtime not in UPGRADE_RUNTIMES:
            raise ValueError(f"Upgrades are not supported for {args.subject}; see its setup guide")
        common = Path(
            trials.output("git", "rev-parse", "--path-format=absolute", "--git-common-dir")
        )
        with (
            trial_guard(runtime_prefix(), exclusive=False) as trial,
            (common / f"{runtime}-upgrade.lock").open("a") as guard,
        ):
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with retain_trial_guards(trial, guard.fileno()):
                run(args.subject, runtime, catalog, args)
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        subprocess.CalledProcessError,
        tarfile.TarError,
    ) as error:
        parser.exit(1, f"Runtime upgrade: {error}\n")
    except KeyboardInterrupt:
        parser.exit(130, "Runtime upgrade interrupted\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

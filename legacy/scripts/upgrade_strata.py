#!/usr/bin/env python3
"""Prepare and check an isolated Strata release on the target workstation."""

import argparse
import fcntl
import hashlib
import json
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import urllib.parse
import urllib.request
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from baseline.host import run_command
from build_runtime import image_check_command
from comfyui_upgrade import DEPENDENCY_FILES
from command_hints import command_hint, link_hint
from docker_bindings import ContainerBinding, inspect_recorded_bindings
from docker_endpoint import DockerEngine
from doctor import check_prepared, read_json, strata_weight_path
from exl3_artifacts import conversion_path
from launcher import (
    Recipe,
    apply_runtime_pin,
    comfyui_data_guard,
    comfyui_storage,
    discover_recipes,
    gpu_groups,
    validate_selection,
)
from lifecycle_locks import data_guard, file_guard, require_data_root, trial_guard
from model_artifacts import artifact_path, file_info, source_bundle
from paths import data_home, runtime_prefix
from preparation_recovery import require_no_interrupted_jobs
from private_records import read_bounded_record
from runtime_selection import (
    Adoption,
    RuntimePin,
    SelectionStack,
    immutable_image,
    installed_registry,
    read_selection,
    recipe_inputs,
    runtime_inputs,
    selection_path,
)
from trial_process import (
    retain_trial_guards,
    run_trial_process,
    trial_sudo_argv,
    trial_sudo_interactive,
)
from upstream_release import IncompatibleRelease

ROOT = Path(__file__).resolve().parents[1]
RUNTIME = Path("runtimes/strata")
LOCK = RUNTIME / "container/versions.lock.json"
DESCRIPTOR = RUNTIME / "runtime.json"
BASE = "rocm/dev-ubuntu-24.04"
ENGINE = "engine/CMakeLists.txt"
TARGETS = "engine/cmake/strata_gpu_engine.cmake"
VISION = "terminal/tools/vision/CMakeLists.txt"
MTP = "terminal/tools/mtp_fetch.py"


def output(*cmd: str, cwd: Path | None = None) -> str:
    return subprocess.check_output(cmd, cwd=cwd or ROOT, text=True).strip()


def docker_query(*arguments: str) -> str:
    return output(*trial_sudo_argv(["sudo", "docker", *arguments]))


def check_trial_worktree(root: Path, path: Path, branch: str) -> None:
    """Check that the trial path is an existing worktree on the expected branch."""

    def git(directory: Path, *args: str) -> str:
        return subprocess.check_output(
            ["git", "--no-optional-locks", "-C", str(directory), *args],
            text=True,
            timeout=15,
        ).strip()

    for directory in (path, root):
        if Path(git(directory, "rev-parse", "--show-toplevel")) != directory:
            raise ValueError(f"Expected a checkout at {directory}")
    git_dir = ("rev-parse", "--path-format=absolute", "--git-common-dir")
    if (
        git(path, *git_dir) != git(root, *git_dir)
        or git(path, "branch", "--show-current") != branch
    ):
        raise ValueError(f"Another checkout occupies {path}")


def worktree(
    root: Path,
    key: str,
    names: tuple[str, ...] = (),
    runtime: str = "strata",
    *,
    update_reference: bool = True,
    start_commit: str | None = None,
) -> Path:
    """Create a sibling trial or resume the matching worktree of this repository."""
    branch = f"{runtime}-{key}"
    path = root.with_name(f"{root.name}-{branch}")
    if path.exists():
        check_trial_worktree(root, path, branch)
        reference = output("git", "rev-parse", "HEAD", cwd=root)
        if update_reference and output("git", "rev-parse", "HEAD", cwd=path) != reference:
            # Git handles conflicts in generated files during the fast-forward.
            changes = output(
                "git",
                "status",
                "--porcelain",
                "--",
                ".",
                f":(exclude){LOCK}",
                f":(exclude){DESCRIPTOR}",
                *(f":(exclude){manifest_path(name)}" for name in names),
                f":(exclude)runtimes/{runtime}/releases/{key}/runtime.json",
                f":(exclude)runtimes/{runtime}/releases/{key}/container/versions.lock.json",
                cwd=path,
            )
            if changes or output("git", "diff", "--cached", "--name-only", cwd=path):
                raise ValueError(f"Review the changes in {path} before updating its reference")
            run_trial_process(
                ["git", "merge", "--ff-only", reference],
                cwd=path,
            )
    else:
        if output("git", "branch", "--list", branch, cwd=root):
            run_trial_process(["git", "worktree", "add", str(path), branch], cwd=root)
        else:
            run_trial_process(
                ["git", "worktree", "add", "-b", branch, str(path), start_commit or "HEAD"],
                cwd=root,
            )
    return path


def inspect_source(files: dict[str, str], requirements: dict[str, dict[str, str]]) -> str:
    """Check the build and preparation contract against the downloaded release."""
    required = [
        MTP,
        ENGINE,
        TARGETS,
        VISION,
        "terminal/serve/server.py",
        "terminal/tools/iq_pack.py",
        "terminal/tools/mtp_pack.py",
        "terminal/tools/mtp_rt.py",
        "terminal/data/expert-profile.bin",
    ]
    for name in required:
        if name not in files:
            raise IncompatibleRelease(f"Unsupported Strata layout: missing {name}")
    for name, target in [(TARGETS, "strata"), (VISION, "strata-vision")]:
        if not re.search(r"add_executable\(\s*" + target + r"\s", files[name], re.I):
            raise IncompatibleRelease(f"Missing CMake target {target} in {name}")
    version = re.search(r"project\(\s*strata\s+VERSION\s+([\d.]+)\b", files[ENGINE], re.I)
    if not version:
        raise IncompatibleRelease(f"Missing Strata project version in {ENGINE}")
    for recipe, mtp in requirements.items():
        vocabulary = "terminal/data/" + mtp["draft_vocabulary"]
        if vocabulary not in files:
            raise ValueError(f"{recipe}: missing {vocabulary} in upstream release")
        revision = re.escape(mtp["revision"])
        if not re.search(rf"""^PINNED_REVISION\s*=\s*["']{revision}["']""", files[MTP], re.M):
            raise ValueError(f"{recipe}: upstream MTP revision differs from its model lock")
    return version[1]


def resolve_revision(repo: str, tag: str) -> str:
    ref = f"refs/tags/{tag}"
    lines = output("git", "ls-remote", "--exit-code", repo, ref, ref + "^{}")
    refs = dict(line.split()[::-1] for line in lines.splitlines())
    revision = refs.get(ref + "^{}", refs[ref])
    if not re.fullmatch("[0-9a-f]{40}", revision):
        raise ValueError(f"Invalid Git revision for {tag}")
    return revision


def release(
    tag: str, requirements: dict[str, dict[str, str]], options: dict[str, bool]
) -> tuple[str, str, str]:
    repo = "https://github.com/Niko1221/Strata.git"
    revision = resolve_revision(repo, tag)
    url = f"https://codeload.github.com/Niko1221/Strata/tar.gz/{revision}"
    with tempfile.TemporaryFile() as archive:
        with urllib.request.urlopen(url, timeout=120) as response:
            shutil.copyfileobj(response, archive)
        archive.seek(0)
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
        archive.seek(0)
        files: dict[str, str] = {}
        with tarfile.open(fileobj=archive, mode="r|gz") as source:
            for member in source:
                if not member.isfile():
                    continue
                name = member.name.partition("/")[2]
                files[name] = ""
                engine_cmake = name.startswith("engine/") and name.endswith(".cmake")
                if name in (ENGINE, TARGETS, VISION, MTP) or (options and engine_cmake):
                    stream = source.extractfile(member)
                    if stream is None:
                        raise ValueError(f"Cannot read {name}")
                    files[name] = stream.read().decode()
    declarations = "\n".join(text for name, text in files.items() if name.startswith("engine/"))
    for key in options:
        if not re.search(rf"(?im)^\s*option\(\s*{key}\s", declarations):
            raise IncompatibleRelease(
                f"Engine does not declare Boolean CMake option {key} in {tag}"
            )
    return revision, digest, inspect_source(files, requirements)


def base_image(tag: str) -> str:
    url = f"https://hub.docker.com/v2/repositories/{BASE}/tags/{tag}"
    with urllib.request.urlopen(url, timeout=30) as response:
        data = json.load(response)
    matches = [
        item["digest"]
        for item in data["images"]
        if item["architecture"] == "amd64" and item["os"] == "linux"
    ]
    if len(matches) != 1 or not re.fullmatch(r"sha256:[0-9a-f]{64}", matches[0]):
        raise ValueError(f"Expected one Linux amd64 manifest for {BASE}:{tag}")
    return f"{BASE}@{matches[0]}"


def settings(path: Path) -> dict[str, Any]:
    config = json.loads(path.read_text())
    if not isinstance(config, dict) or set(config) != {
        "base_tag",
        "image_suffix",
        "engine_options",
        "max_jobs",
    }:
        raise ValueError("Expected base_tag, image_suffix, engine_options and max_jobs in config")
    if not re.fullmatch(r"[\w][\w.-]{0,127}", config["base_tag"], re.ASCII):
        raise ValueError("Invalid ROCm tag")
    if not re.fullmatch(r"(?:-[a-z0-9][a-z0-9.-]*)?", config["image_suffix"]):
        raise ValueError("image_suffix must be empty or a lowercase suffix beginning with '-'")
    if type(config["max_jobs"]) is not int or config["max_jobs"] < 1:
        raise ValueError("max_jobs must be a positive integer")
    options = config["engine_options"]
    fixed = {"STRATA_ENABLE_HIP", "STRATA_ENABLE_CUDA", "STRATA_BUILD_TESTS", "STRATA_PORTABLE"}
    if not isinstance(options, dict) or any(
        not re.fullmatch(r"STRATA_[A-Z0-9_]+", key) or key in fixed or type(value) is not bool
        for key, value in options.items()
    ):
        raise ValueError("engine_options takes additional STRATA_* Boolean CMake options")
    return config


def build_fingerprint(candidate: Path, runtime: str) -> str:
    # Include all tracked container build inputs except the generated lock itself.
    fingerprint = hashlib.sha256()
    container = Path("runtimes") / runtime / "container"
    for name in sorted(output("git", "ls-files", str(container), cwd=candidate).splitlines()):
        if Path(name) != container / "versions.lock.json":
            fingerprint.update(
                name.encode() + b"\0" + hashlib.sha256((candidate / name).read_bytes()).digest()
            )
    return fingerprint.hexdigest()


def verify_comfyui_image_lock(
    image: str, contents: bytes, *, docker: Callable[..., str] = docker_query
) -> None:
    digest, _, _ = docker(
        "run",
        "--rm",
        "--pull=never",
        "--network=none",
        "--entrypoint",
        "sha256sum",
        image,
        "/opt/build/versions.lock.json",
    ).partition(" ")
    if digest != hashlib.sha256(contents).hexdigest():
        raise ValueError(f"Image lock mismatch: {image}")


def build_or_check(
    candidate: Path, image: str, lock: dict[str, Any], jobs: int, runtime: str = "strata"
) -> str:
    image_id = output("sudo", "docker", "image", "ls", "--no-trunc", "-q", image)
    if not image_id:
        run_trial_process(
            [
                sys.executable,
                "scripts/build_runtime.py",
                runtime,
                "--version",
                image.rsplit(":", 1)[1],
                "--max-jobs",
                str(jobs),
            ],
            cwd=candidate,
        )
        image_id = output("sudo", "docker", "image", "inspect", "--format", "{{.Id}}", image)
    key = image.rsplit(":", 1)[1]
    pins = candidate / "runtimes" / runtime / "releases" / key
    check_candidate_image(image_id, lock, pins, runtime, tag=image)
    return image_id


def check_candidate_image(
    image_id: str, lock: dict[str, Any], pins: Path, runtime: str, *, tag: str | None = None
) -> None:
    """Check the embedded lock and GPU support of an already selected image."""
    if runtime == "comfyui":
        verify_comfyui_image_lock(image_id, (pins / "container/versions.lock.json").read_bytes())
    else:
        saved = docker_query(
            "run",
            "--rm",
            "--pull=never",
            "--network=none",
            "--entrypoint",
            "cat",
            image_id,
            "/opt/build/versions.lock.json",
        )
        if json.loads(saved) != lock:
            if tag is not None:
                raise ValueError(f"{tag} already has different inputs; select a new image_suffix")
            raise ValueError(f"Image {image_id} already has different inputs")
    print(f"Checking image {image_id}", flush=True)
    run_trial_process(image_check_command(image_id, gpu_groups()))


def upgrade(tag: str, config: dict[str, Any], prepare_only: bool) -> None:
    key = tag + config["image_suffix"]
    if not re.fullmatch(r"v\d+(?:\.\d+)+(?:-[a-zA-Z0-9.-]+)?", tag) or len(key) > 128:
        raise ValueError("Expected a Strata release tag such as v0.2.18")
    record = trial_record(key)
    prior = json.loads(record.read_text()) if record.exists() else {}
    models = data_home().resolve()
    recipes = discover_recipes(ROOT / "recipes", local=False)
    if prior:
        names = trial_names(prior["files"])
    else:
        names = [
            name
            for name, recipe in recipes.items()
            if recipe.adapter == "strata"
            and (
                weights := source_bundle(
                    models, read_json(recipe.directory / "config/models.lock.json")["model_id"]
                )
            ).is_dir()
            and any(weights.iterdir())
        ]
    if not names:
        raise ValueError(f"No installed Strata models found under {models / 'recipes'}")
    print("Selected local Strata recipes:", *names, sep="\n  ", flush=True)
    requirements = {}
    for name in names:
        recipe = recipes[name]
        if recipe.adapter != "strata":
            raise ValueError(f"{name} no longer selects Strata")
        model_lock = json.loads((recipe.directory / "config/models.lock.json").read_text())
        for item in model_lock["files"]:
            shard = strata_weight_path(models / recipe.data_subpath, model_lock, item["path"])
            if not shard.is_file() or shard.stat().st_size != item["size_bytes"]:
                raise ValueError(f"Incomplete local preparation for {name}: {shard}")
        requirements[name] = model_lock["mtp"]
    descriptor = json.loads((ROOT / DESCRIPTOR).read_text())
    lock = json.loads((ROOT / LOCK).read_text())
    rev, digest, version = release(tag, requirements, config["engine_options"])
    base = base_image(config["base_tag"])
    image = descriptor["image"].rsplit(":", 1)[0] + ":" + key
    print(
        f"Strata: {descriptor['engine_source_version']} -> {tag} ({rev})\n"
        f"Engine: {descriptor['engine_version']} -> {version}\n"
        f"ROCm: {lock['base_tag']} -> {config['base_tag']} ({base})\nImage: {image}",
        flush=True,
    )
    candidate = worktree(ROOT, key, tuple(names))
    lock.update(
        base_image=base,
        base_tag=config["base_tag"],
        layout="engine-terminal",
        engine_options=config["engine_options"],
        build_inputs_sha256=build_fingerprint(candidate, "strata"),
    )
    lock["sources"]["strata"].update(revision=rev, sha256=digest)
    descriptor.update(engine_version=version, engine_source_version=tag, image=image)
    pins = RUNTIME / "releases" / key
    # Preserve edits unless they exactly match the generated trial inputs.
    for path, expected in ((LOCK, lock), (DESCRIPTOR, descriptor)):
        saved = json.loads((candidate / path).read_text())
        if saved != json.loads((ROOT / path).read_text()):
            if saved != expected:
                raise ValueError(f"Conflicting shared runtime edits at {candidate / path}")
            run_trial_process(["git", "restore", "--", str(path)], cwd=candidate)
    generated = {
        str(pins / "container/versions.lock.json"): lock,
        str(pins / "runtime.json"): descriptor,
    }
    for name in names:
        path = manifest_path(name)
        manifest = json.loads((ROOT / path).read_text())
        manifest["runtime"] = f"strata/releases/{key}"
        generated[str(path)] = manifest
    state = stage_files(record, prior, generated, candidate, models, names)
    if prepare_only:
        return
    image_id = build_or_check(candidate, image, lock, config["max_jobs"])
    save(record, {**prior, **state, "image_id": image_id})
    for index, name in enumerate(names, 1):
        print(f"\nPreparing recipe {index}/{len(names)}  {name}", flush=True)
        print(
            command_hint(
                "If local sources are missing, review and run Prepare outside this trial",
                ["llm-recipes", "prepare", name, "--models", str(models)],
                stream=sys.stdout,
            ),
            flush=True,
        )
        run_trial_process(
            [
                sys.executable,
                "runtimes/strata/scripts/prepare_models.py",
                "--recipe",
                str(manifest_path(name).parents[1]),
                "--models",
                str(models),
                "--runtime-image",
                image_id,
            ],
            cwd=candidate,
        )
    print(f"\nStrata {key} preparation complete")
    print(f"Candidate checkout  {candidate}")
    print(f"Models root         {models}")
    print("\nChoose one recipe and one action. The baseline starts its own server.")
    print("Stop any interactive server before running a baseline or switching recipes.")
    print(command_hint("Use the candidate checkout", ["cd", str(candidate)], stream=sys.stdout))
    model_args = candidate_model_args(candidate, models)
    for index, name in enumerate(names, 1):
        print(f"\n[{index}/{len(names)}] {name}")
        print(
            command_hint(
                "Start a foreground server",
                ["python3", "scripts/launch.py", "start", name, *model_args],
                stream=sys.stdout,
            )
        )
        print(
            command_hint(
                "Run the baseline",
                ["python3", "scripts/run_baseline.py", "run", name, *model_args],
                stream=sys.stdout,
            )
        )


def candidate_model_args(candidate: Path, models: Path) -> list[str]:
    """Retain a relative data-home override when changing into the candidate checkout."""
    return [] if (candidate / data_home()).resolve() == models else ["--models", str(models)]


def expected_trial_files(pins: Path, names: list[str]) -> set[str]:
    files = {str(manifest_path(name)) for name in names}
    files.update(str(pins / name) for name in ("runtime.json", "container/versions.lock.json"))
    if pins.parts[:2] == ("runtimes", "comfyui"):
        files.update(str(pins / "container" / name) for name in DEPENDENCY_FILES)
    return files


def trial_file_value(path: Path, value: object) -> object:
    if isinstance(value, str):
        return value
    if path.parts[:2] == ("runtimes", "comfyui") and path.name == "versions.lock.json":
        return json.dumps(value, indent=2) + "\n"
    return value


def trial_json(value: object) -> dict[str, Any]:
    """Read a JSON trial pin supplied as exact recorded text or as an object."""
    contents = json.loads(value) if isinstance(value, str) else value
    if not isinstance(contents, dict):
        raise ValueError("Expected a JSON object in trial pins")
    return contents


def matches_trial_file(path: Path, value: object) -> bool:
    if isinstance(value, str):
        return read_bounded_record(path) == value.encode("utf-8")
    contents: object = json.loads(read_bounded_record(path))
    return contents == value


def _replace_trial_file(
    path: Path,
    contents: str,
    *,
    scratch: Path,
    check_destination: Callable[[], object] | None = None,
) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        prefix=".trial-", dir=scratch, delete_on_close=False
    ) as temporary:
        temporary.write(contents.encode("utf-8"))
        temporary.close()
        if check_destination is not None:
            check_destination()
        Path(temporary.name).replace(path)


def check_stage_destination(path: Path, value: object, original_manifest: bytes | None) -> bool:
    """Reject conflicting files and report whether the expected file is already staged."""
    if path.is_symlink() or path.resolve() != path:
        raise ValueError(f"Invalid candidate file: {path}")
    try:
        info = path.lstat()
    except FileNotFoundError:
        return False
    if stat.S_ISREG(info.st_mode):
        if matches_trial_file(path, value):
            return True
        if original_manifest is not None and read_bounded_record(path) == original_manifest:
            return False
    raise ValueError(f"Conflicting candidate file: {path}")


def save_trial_file(path: Path, value: object, *, scratch: Path, original: bytes | None) -> None:
    if path.is_file() and matches_trial_file(path, value):
        return
    _replace_trial_file(
        path,
        value if isinstance(value, str) else json.dumps(value, indent=2) + "\n",
        scratch=scratch,
        check_destination=lambda: check_stage_destination(path, value, original),
    )


def stage_files(
    record: Path,
    prior: dict[str, Any],
    generated: dict[str, Any],
    candidate: Path,
    models: Path,
    names: list[str],
    *,
    metadata: dict[str, Any] | None = None,
    source: Path | None = None,
) -> dict[str, Any]:
    state = {
        **(metadata or {}),
        "files": generated,
        "models": str(models),
        "candidate": str(candidate),
    }
    if prior and (
        prior["models"] != str(models)
        or prior["candidate"] != str(candidate)
        or any(generated.get(path) != contents for path, contents in prior["files"].items())
    ):
        raise ValueError(f"Conflicting trial inputs at {record}")
    manifests = {manifest_path(name) for name in names}
    root = source or ROOT
    writes = []
    for name, value in generated.items():
        path = Path(name)
        if path.is_absolute() or ".." in path.parts:
            raise ValueError(f"Invalid candidate file: {name}")
        dest = candidate / path
        contents = trial_file_value(path, value)
        original = (root / path).read_bytes() if path in manifests else None
        check_stage_destination(dest, contents, original)
        writes.append((dest, contents, original))
    save(record, {**prior, **state})
    # Stage beside the worktree so a hard stop cannot leave scratch in the checkout.
    for dest, contents, original in writes:
        save_trial_file(dest, contents, scratch=candidate.parent, original=original)
    return state


def manifest_path(name: str) -> Path:
    return Path("recipes") / name / "config/launch.json"


def trial_names(files: dict[str, Any]) -> list[str]:
    return sorted(
        path.parts[1]
        for filename in files
        if (path := Path(filename)).match("recipes/*/config/launch.json")
        and len(path.parts) == 4
        and path.parts[1] != ".."
    )


def save(path: Path, value: object) -> None:
    if not path.exists() or json.loads(path.read_text()) != value:
        _replace_trial_file(path, json.dumps(value, indent=2) + "\n", scratch=path.parent)


def trial_record(key: str, runtime: str = "strata") -> Path:
    common = Path(output("git", "rev-parse", "--path-format=absolute", "--git-common-dir"))
    return common / f"{runtime}-trials" / (key + ".json")


def check_ready_recipe(
    recipe: Recipe, models: Path, *, docker: Callable[..., str] = docker_query
) -> None:
    finding = check_prepared(recipe, models)
    if finding.status != "PASS":
        raise ValueError(finding.detail)
    lock_path = recipe.runtime_directory / "container/versions.lock.json"
    if recipe.adapter == "comfyui":
        verify_comfyui_image_lock(recipe.image, lock_path.read_bytes(), docker=docker)
        return
    saved = docker(
        "run",
        "--pull=never",
        "--rm",
        "--network=none",
        "--entrypoint",
        "cat",
        recipe.image,
        "/opt/build/versions.lock.json",
    )
    if json.loads(saved) != json.loads(lock_path.read_text()):
        raise ValueError(f"Image lock mismatch: {recipe.image}")


def _pin(recipe: Recipe, source: str, image: str) -> RuntimePin:
    return RuntimePin(
        recipe.runtime,
        source,
        immutable_image(image),
        runtime_inputs(recipe.runtime_directory, recipe.runtime_source),
    )


def _image_id(image: str, docker: Callable[..., str] = docker_query) -> str:
    return immutable_image(docker("image", "inspect", "--format", "{{.Id}}", image))


def _accepted_smoke(state: dict[str, Any], name: str, image: str) -> str:
    smoke = state.get("model_smoke")
    if isinstance(smoke, dict) and smoke.get("image_id") == image:
        recipes = smoke.get("recipes")
        if isinstance(recipes, dict):
            receipt = recipes.get(name)
            if isinstance(receipt, str) and re.fullmatch(r"[a-f0-9]{64}", receipt):
                return receipt
    raise ValueError(f"{name}: missing verified model smoke receipt")


def github_pull_request_url(remote: str, branch: str) -> str | None:
    """Return a GitHub PR creation link without exposing credentials in the remote URL."""
    prefix = "git@github.com:"
    if remote.startswith(prefix):
        repository = remote.removeprefix(prefix)
    else:
        try:
            url = urllib.parse.urlsplit(remote)
        except ValueError:
            return None
        if url.scheme not in ("https", "http", "ssh") or url.hostname != "github.com":
            return None
        repository = url.path.removeprefix("/")
    repository = repository.rstrip("/").removesuffix(".git")
    if not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repository):
        return None
    return f"https://github.com/{repository}/pull/new/{urllib.parse.quote(branch, safe='')}"


def print_adoption_hints(candidate: Path, branch: str) -> None:
    """Explain how to publish the selection and retire the worktree without rolling back."""
    git = ["git", "-C", str(ROOT)]
    candidate_git = ["git", "-C", str(candidate)]
    remote = run_command([*candidate_git, "remote", "get-url", "--push", "origin"])
    refresh = ["python3", str(ROOT / "scripts/install.py"), "install"]
    print(
        "The verified release uses this worktree until a matching installed snapshot promotes it."
    )
    if remote.returncode == 0 and (origin := remote.stdout.strip()):
        print(
            command_hint(
                "Publish the adoption branch",
                [*candidate_git, "push", "-u", "origin", branch],
                stream=sys.stdout,
            )
        )
        if url := github_pull_request_url(origin, branch):
            print(link_hint("Open a pull request after pushing", url, stream=sys.stdout))
        print(
            command_hint(
                "After merging, stop running recipes and refresh the installed launcher",
                [*git, "pull", "--ff-only"],
                refresh,
                stream=sys.stdout,
            )
        )
    else:
        print(
            command_hint(
                "Merge the adoption branch into your main checkout, then stop recipes and install",
                refresh,
                stream=sys.stdout,
            )
        )
    print(
        '\nWait for "promoted <release> from <worktree> to the installed snapshot" for this exact '
        "worktree and every recipe using it; keep it if any verified selection still needs it."
    )
    print(
        command_hint(
            "Remove the trial worktree and its folder",
            [*git, "worktree", "remove", str(candidate)],
            stream=sys.stdout,
        )
    )
    print(
        command_hint(
            "Optionally remove the merged local branch",
            [*git, "branch", "-d", branch],
            stream=sys.stdout,
        )
    )
    print("\nKeep the image and prepared model files. `--delete` is for rollback or discard.")


def snapshot_comfyui_users(
    models: Path, key: str, recipes: dict[str, Recipe], names: list[str]
) -> None:
    for name in names:
        if output("sudo", "docker", "ps", "-q", "--filter", f"label=io.llm-recipes.recipe={name}"):
            raise ValueError(f"Stop running ComfyUI instances for {name} before adoption")
    for name in names:
        user = comfyui_storage(recipes[name], models)["user"]
        if user.resolve() != user:
            raise ValueError(f"Refusing to back up redirected ComfyUI user data: {user}")
        if not user.exists():
            continue
        parent = artifact_path(models, f"comfyui-backups/{key}/{name}")
        parent.mkdir(parents=True, exist_ok=True)
        save_dir = Path(tempfile.mkdtemp(prefix="before-adoption-", dir=parent))
        try:
            shutil.copytree(user, save_dir / "user", symlinks=True)
        except OSError, KeyboardInterrupt:
            shutil.rmtree(save_dir)
            raise
        print(f"ComfyUI user-data backup (restore manually if needed): {save_dir / 'user'}")


def manage(
    key: str,
    delete: bool,
    runtime: str = "strata",
    *,
    verify_adoption: Callable[[dict[str, Any], str], None] | None = None,
    recipe_name: str | None = None,
) -> None:
    with (
        trial_guard(runtime_prefix(), exclusive=False) as trial,
        retain_trial_guards(trial),
        ExitStack() as guards,
    ):
        manage_trial(
            key, delete, guards, runtime, verify_adoption=verify_adoption, recipe_name=recipe_name
        )


def _directory_exists(path: Path) -> bool:
    try:
        observed = path.lstat()
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(observed.st_mode) or path.resolve(strict=True) != path:
        raise ValueError(f"Unexpected or redirected trial directory: {path}")
    return True


def _check_exl3_rollback(
    prepared: Path, model_lock: dict[str, Any], build: dict[str, Any], *, pinned: bool
) -> None:
    draft = conversion_path(prepared, model_lock)
    partial = draft.with_name(f".{draft.name}.partial")
    entries = tuple(prepared.iterdir())
    if not entries:
        return
    if pinned and entries == (partial,) and _directory_exists(partial):
        marker = artifact_path(partial, "preparing.json")
        file_info(marker)
        owner = {"image": build, "models": model_lock}
        if read_json(marker) not in (owner, {**owner, "operation": "exl3-draft"}):
            raise ValueError(f"Unexpected partial preparation at {partial}")
        return
    allowed = {draft.name, model_lock["conversion"]["work_directory"]}
    if any(path.is_symlink() or path.name not in allowed for path in entries):
        raise ValueError(f"Unexpected converted draft directory: {prepared}")
    receipt = read_json(artifact_path(draft, "prepared.json"))
    if receipt.get("build") != build:
        raise ValueError(f"Unexpected preparation at {prepared}")


@dataclass(frozen=True)
class AttachedTrialScope:
    source: Path
    prefix: Path
    models: Path
    record: Path
    installation_guard: int
    data_identity: tuple[int, int] | None = None


def manage_trial(
    key: str,
    delete: bool,
    guards: ExitStack,
    runtime: str,
    *,
    verify_adoption: Callable[[dict[str, Any], str], None] | None = None,
    recipe_name: str | None = None,
    attachment: AttachedTrialScope | None = None,
) -> None:
    record = attachment.record if attachment else trial_record(key, runtime)
    source = attachment.source if attachment else ROOT
    candidate = source.with_name(f"{source.name}-{runtime}-{key}")
    try:
        if record.resolve() != record:
            raise ValueError(f"Redirected trial record: {record}")
        state = json.loads(record.read_text())
    except FileNotFoundError as error:
        if delete and not _directory_exists(candidate):
            return
        raise ValueError(f"Run the upgrade command for {key} first") from error
    if (attachment is not None) != ("build_attachment" in state):
        raise ValueError("Use llm-recipes runtime-trial with the original attachment scope")
    models = attachment.models if attachment else data_home().resolve()
    if state["candidate"] != str(candidate) or state["models"] != str(models):
        raise ValueError("Use the checkout and model root that prepared this trial")
    pins = Path("runtimes") / runtime / "releases" / key
    files = state["files"]
    names = trial_names(files)
    manifests = {str(manifest_path(name)) for name in names}
    if not names or set(files) != expected_trial_files(pins, names):
        raise ValueError("Invalid trial record")
    image = trial_json(files[str(pins / "runtime.json")])["image"]
    branch = f"{runtime}-{key}"
    if attachment is None and _directory_exists(candidate):
        common = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
        if (
            output(*common, cwd=candidate) != output(*common)
            or output("git", "branch", "--show-current", cwd=candidate) != branch
        ):
            raise ValueError(f"Unexpected trial checkout at {candidate}")
        extra = output(
            "git",
            "status",
            "--porcelain",
            "--",
            ".",
            *(f":(exclude){f}" for f in files),
            cwd=candidate,
        )
        staged = output("git", "diff", "--cached", "--name-only", cwd=candidate).splitlines()
        if extra or (set(staged) - set(files)) or (delete and staged):
            raise ValueError(f"Preserve pending edits in {candidate} first")
        for name, value in files.items():
            path = candidate / name
            if path.resolve() != path:
                raise ValueError(f"Redirected trial file: {path}")
            expected = trial_file_value(Path(name), value)
            if path.exists() and matches_trial_file(path, expected):
                continue
            if delete and (
                not path.exists()
                or (name in manifests and path.read_bytes() == (ROOT / name).read_bytes())
            ):
                continue
            raise ValueError(f"Modified trial file: {path}")
    prefix = attachment.prefix if attachment else runtime_prefix().expanduser().resolve()
    app = prefix / "app"
    if not delete and verify_adoption is None:
        raise ValueError(
            command_hint(
                "Verify and adopt the trial through upgrade_runtime.py",
                [sys.executable, str(ROOT / "scripts/upgrade_runtime.py"), runtime, "--adopt", key],
                stream=sys.stderr,
            )
        )
    installation = (
        attachment.installation_guard
        if attachment
        else guards.enter_context(file_guard(prefix / ".install.lock", exclusive=True))
    )
    if runtime == "comfyui":
        comfyui = guards.enter_context(comfyui_data_guard(models, exclusive=True))
        guards.enter_context(retain_trial_guards(comfyui))
    data_identity = attachment.data_identity if attachment else None
    data = guards.enter_context(data_guard(models, exclusive=True, expected_identity=data_identity))
    guards.enter_context(retain_trial_guards(installation, data))
    require_no_interrupted_jobs(prefix, models)
    consumers = [recipe_name] if recipe_name is not None else names
    if not set(consumers) <= set(names):
        raise ValueError("Requested recipe is not part of this trial")
    selections = {name: read_selection(prefix, name) for name in consumers}
    active: dict[str, SelectionStack] = {}
    for name, stack in selections.items():
        if stack and any(entry.trial == str(candidate) for entry in stack.entries):
            if stack.entries[-1].trial != str(candidate):
                raise ValueError("A newer trial is active; roll it back first")
            if (stack.registry, stack.models) != (str(record.parents[1]), str(models)):
                raise ValueError(f"{name}: selection belongs to another registry or data root")
            active[name] = stack
    if not delete:
        assert verify_adoption is not None
        _publish_adoptions(
            prefix,
            candidate,
            record,
            state,
            files,
            image,
            runtime,
            key,
            models,
            selections,
            active,
            verify_adoption,
            commit_trial=attachment is None,
            data_identity=data_identity,
        )
        return

    if attachment is not None:
        if not active:
            raise ValueError("The attached trial is not selected for this recipe")
        engine = DockerEngine.current(interactive=trial_sudo_interactive())
        daemon = engine.identity()
        prepared = models / manifest_path(names[0]).parents[1] / "prepared" / key
        scopes = tuple(path for path in (candidate, prepared) if _directory_exists(path))

        def shared_models_mount(binding: ContainerBinding) -> bool:
            # An unrelated recipe's standard read-only data mount does not select this trial.
            return (
                binding.canonical_bind
                and binding.source == models
                and binding.destination == "/models"
                and not binding.writable
                and binding.managed_recipe not in (None, names[0])
                and not candidate.is_relative_to(models)
                and not models.is_relative_to(candidate)
            )

        _require_no_trial_mounts(scopes, prefix, engine, ignore=shared_models_mount)
        rollbacks = _rollback_selections(app, active, models, engine.observe)
        if engine.identity() != daemon:
            raise ValueError("Docker daemon changed during rollback inspection")
        _save_rollbacks(prefix, rollbacks)
        print(f"Rolled back {key} for {', '.join(active)}; retaining build and trial artifacts.")
        return

    scoped_group = recipe_name is not None and len(names) > 1
    if scoped_group and not active:
        raise ValueError(
            command_hint(
                "Use the runtime family to discard a multi-recipe trial",
                [
                    sys.executable,
                    str(ROOT / "scripts/upgrade_runtime.py"),
                    runtime,
                    "--delete",
                    key,
                ],
                stream=sys.stderr,
            )
        )

    # A published default still owns the image, release source and versioned preparation.
    published = [
        path
        for checkout in (ROOT, app)
        for path in (checkout / "recipes").glob("*/config/launch.json")
        if json.loads(path.read_text()).get("runtime") == f"{runtime}/releases/{key}"
    ]
    if published and not active:
        raise ValueError(
            f"{published[0]} still selects {key}; revert the published selection first"
        )
    engine = DockerEngine.current(interactive=True)
    daemon = engine.identity()
    docker = engine.observe
    if published or scoped_group:
        rollbacks = _rollback_selections(app, active, models, docker)
        if engine.identity() != daemon:
            raise ValueError("Docker daemon changed during rollback inspection")
        _save_rollbacks(prefix, rollbacks)
        print(f"Rolled back {key} for {', '.join(active)}; retaining shared trial artifacts.")
        return
    image_query = ("image", "ls", "--no-trunc", "-q", image)
    tagged_id = docker(*image_query)
    image_id = state.get("image_id") or tagged_id
    for ancestor in {image_id, tagged_id} - {None, ""}:
        if docker("container", "ls", "-aq", "--filter", f"ancestor={ancestor}"):
            raise ValueError(f"A container still uses {image}")
    directories: list[Path] = []
    for name in [] if runtime == "comfyui" else names:
        root = models / manifest_path(name).parents[1]
        guard_roots = (root, root / "prepared") if runtime == "exllamav3-tabbyapi" else (root,)
        for guard_root in guard_roots:
            if _directory_exists(guard_root):
                guard = guards.enter_context(artifact_path(guard_root, ".prepare.lock").open("a"))
                fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
                guards.enter_context(retain_trial_guards(guard.fileno()))
        prepared = root / "prepared" / key
        partial = prepared.with_name("." + key + ".partial")
        if any(path.resolve() != path for path in [prepared, partial]):
            raise ValueError("Refusing to remove a redirected preparation directory")
        if (
            _directory_exists(partial)
            and any(path.name != "preparing.json" for path in partial.iterdir())
            and json.loads((partial / "preparing.json").read_text()).get("image")
            != files[str(pins / "container/versions.lock.json")]
        ):
            raise ValueError(f"Unexpected partial preparation at {partial}")
        if _directory_exists(prepared):
            build = files[str(pins / "container/versions.lock.json")]
            if runtime == "exllamav3-tabbyapi":
                model_lock = state.get("model_locks", {}).get(name)
                pinned = model_lock is not None
                if model_lock is None:
                    model_lock = read_json(ROOT / manifest_path(name).parent / "models.lock.json")
                _check_exl3_rollback(prepared, model_lock, build, pinned=pinned)
            elif read_json(prepared / "prepared.json").get("image") != build:
                raise ValueError(f"Unexpected preparation at {prepared}")
        directories.extend((prepared, partial))
    image_present = bool(
        image_id and (image_id == tagged_id or docker(*image_query[:-1], image_id))
    )
    if image_present and runtime == "comfyui":
        lock = json.dumps(files[str(pins / "container/versions.lock.json")], indent=2) + "\n"
        verify_comfyui_image_lock(image_id, lock.encode("utf-8"), docker=docker)
    elif image_present:
        embedded = docker(
            "run",
            "--pull=never",
            "--rm",
            "--network=none",
            "--entrypoint",
            "cat",
            image_id,
            "/opt/build/versions.lock.json",
        )
        if json.loads(embedded) != files[str(pins / "container/versions.lock.json")]:
            raise ValueError(f"Image tag belongs to another build: {image}")
    rollbacks = _rollback_selections(app, active, models, docker)
    scopes = tuple(path for path in (candidate, *directories) if _directory_exists(path))
    _require_no_trial_mounts(scopes, prefix, engine)
    if engine.identity() != daemon or docker(*image_query) != tagged_id:
        raise ValueError("Docker daemon or trial image changed during rollback inspection")
    _save_rollbacks(prefix, rollbacks)
    if _directory_exists(candidate):
        for name in files:
            tracked = output("git", "ls-files", "--", name, cwd=candidate)
            if tracked:
                run_trial_process(["git", "restore", "--", name], cwd=candidate)
            else:
                (candidate / name).unlink(missing_ok=True)
        run_trial_process(["git", "worktree", "remove", str(candidate)], cwd=ROOT)
    if image_id and image_id == tagged_id:
        if engine.identity() != daemon or docker(*image_query) != tagged_id:
            raise ValueError("Docker daemon or trial image changed before image removal")
        run_trial_process(engine.argv("image", "rm", image))
    for directory in directories:
        if _directory_exists(directory):
            shutil.rmtree(directory)
    if output("git", "branch", "--merged", "HEAD", "--list", branch):
        run_trial_process(["git", "branch", "-d", branch], cwd=ROOT)
    record.unlink()
    print(f"Removed trial {key}. Any unmerged adoption commit remains on {branch}.")


def _require_no_trial_mounts(
    scopes: tuple[Path, ...],
    prefix: Path,
    engine: DockerEngine,
    *,
    ignore: Callable[[ContainerBinding], bool] | None = None,
) -> None:
    for binding in inspect_recorded_bindings(scopes, prefix=prefix, current=engine):
        if ignore is not None and ignore(binding):
            continue
        raise ValueError(
            f"A container still mounts trial artifacts: {binding.container} ({binding.source})"
        )


def _save_rollbacks(prefix: Path, rollbacks: dict[str, SelectionStack | None]) -> None:
    for name, replacement in rollbacks.items():
        save(selection_path(prefix, name), replacement.record() if replacement else [])


def _publish_adoptions(
    prefix: Path,
    candidate: Path,
    record: Path,
    state: dict[str, Any],
    files: dict[str, Any],
    image: str,
    runtime: str,
    key: str,
    models: Path,
    selections: dict[str, SelectionStack | None],
    active: dict[str, SelectionStack],
    verify_adoption: Callable[[dict[str, Any], str], None],
    *,
    commit_trial: bool,
    data_identity: tuple[int, int] | None = None,
) -> None:
    app = prefix / "app"
    stamp = read_json(app / "VERSION")
    if stamp.get("runtime_selection") != 1 or (
        runtime == "comfyui" and stamp.get("comfyui_data_guard") is not True
    ):
        raise ValueError(
            command_hint(
                "Refresh the installed launcher before adopting",
                [sys.executable, str(ROOT / "scripts/install.py"), "install"],
                stream=sys.stderr,
            )
        )
    registry = installed_registry(app)
    if registry != str(record.parents[1]):
        raise ValueError("Installed snapshot belongs to another trial registry")
    verify_adoption(state, image)
    image_id = immutable_image(state.get("image_id"))
    installed: dict[str, Recipe] = {}
    updates: dict[str, SelectionStack] = {}
    for name, previous in selections.items():
        receipt = _accepted_smoke(state, name, image_id)
        canonical = discover_recipes(app / "recipes", name=name, local=False)[name]
        installed[name] = canonical
        trial = discover_recipes(candidate / "recipes", name=name, local=False)[name]
        inputs = recipe_inputs(canonical.directory)
        if inputs != recipe_inputs(trial.directory):
            raise ValueError(f"{name}: trial settings differ from the canonical recipe inputs")
        pin = _pin(trial, str(candidate), image_id)
        selected = apply_runtime_pin(canonical, app, pin)
        stack = previous
        if stack is not None:
            validate_selection(canonical, app, stack)
            if stack.models != str(models):
                raise ValueError(f"{name}: predecessor was verified for another data root")
            predecessor = apply_runtime_pin(canonical, app, stack.active)
            if _image_id(predecessor.image) != predecessor.image:
                raise ValueError(f"{name}: predecessor image differs from its verified identity")
        else:
            baseline = _pin(canonical, "installed", _image_id(canonical.image))
            apply_runtime_pin(canonical, app, baseline)
            stack = SelectionStack(name, registry, str(models), inputs, baseline, ())
        if runtime != "comfyui":
            check_ready_recipe(selected, models)
        if name not in active:
            updates[name] = replace(
                stack, entries=(*stack.entries, Adoption(str(candidate), receipt, pin))
            )
        elif stack.active.image != pin.image or stack.active.inputs != pin.inputs:
            raise ValueError(f"{name}: active adoption already pins different verified inputs")
    if runtime == "comfyui" and updates:
        snapshot_comfyui_users(models, key, installed, sorted(updates))
    if commit_trial:
        run_trial_process(["git", "add", "--", *files], cwd=candidate)
        if output("git", "diff", "--cached", "--name-only", cwd=candidate):
            run_trial_process(
                [
                    "git",
                    "commit",
                    "-m",
                    f"Select {runtime} {key} for {len(selections)} local recipes",
                ],
                cwd=candidate,
            )
    if data_identity is not None:
        require_data_root(models, data_identity)
    for name, stack in updates.items():
        save(selection_path(prefix, name), stack.record())
    print(f"Adopted {key} for {', '.join(selections)}.")
    if commit_trial:
        print_adoption_hints(candidate, f"{runtime}-{key}")


def _rollback_selections(
    app: Path,
    active: dict[str, SelectionStack],
    models: Path,
    docker: Callable[..., str],
) -> dict[str, SelectionStack | None]:
    updates: dict[str, SelectionStack | None] = {}
    for name, stack in active.items():
        canonical = discover_recipes(app / "recipes", name=name, local=False)[name]
        validate_selection(canonical, app, stack)
        apply_runtime_pin(canonical, app, stack.active)
        previous = replace(stack, entries=stack.entries[:-1])
        predecessor = apply_runtime_pin(canonical, app, previous.active)
        if _image_id(predecessor.image, docker) != predecessor.image:
            raise ValueError(
                f"{name}: rollback image identity differs from the recorded predecessor"
            )
        if predecessor.adapter == "comfyui":
            lock = predecessor.runtime_directory / "container/versions.lock.json"
            verify_comfyui_image_lock(predecessor.image, lock.read_bytes(), docker=docker)
        else:
            check_ready_recipe(predecessor, models, docker=docker)
        if previous.entries:
            updates[name] = previous
            continue
        # Only the exact recorded immutable ID can replace a baseline-only receipt.
        updates[name] = (
            None
            if canonical.runtime == predecessor.runtime and canonical.image == predecessor.image
            else replace(previous, restore_baseline=True)
        )
    return updates


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="Upstream release tag, for example v0.2.18")
    parser.add_argument("--config", type=Path, default=ROOT / RUNTIME / "upgrade.json")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--adopt", action="store_true", help="Use upgrade_runtime.py to verify and adopt this trial"
    )
    modes.add_argument(
        "--delete",
        action="store_true",
        help="Restore the prior local selection and remove trial artifacts",
    )
    modes.add_argument(
        "--prepare-only", action="store_true", help="Resolve and write inputs; skip Docker"
    )
    args = parser.parse_args()
    try:
        common = Path(output("git", "rev-parse", "--path-format=absolute", "--git-common-dir"))
        with (
            trial_guard(runtime_prefix(), exclusive=False) as trial,
            (common / "strata-upgrade.lock").open("a") as guard,
        ):
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
            with retain_trial_guards(trial, guard.fileno()):
                config = settings(args.config)
                if not re.fullmatch(r"v\d+(?:\.\d+)+(?:-[a-zA-Z0-9.-]+)?", args.tag):
                    raise ValueError("Invalid release tag")
                if args.adopt or args.delete:
                    manage(args.tag + config["image_suffix"], args.delete)
                else:
                    upgrade(args.tag, config, args.prepare_only)
    except BlockingIOError:
        parser.exit(1, "Another Strata upgrade is in progress\n")
    except (
        KeyError,
        TypeError,
        ValueError,
        OSError,
        tarfile.TarError,
        subprocess.CalledProcessError,
    ) as error:
        parser.exit(1, f"Strata upgrade: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

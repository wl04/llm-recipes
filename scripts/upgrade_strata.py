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
from pathlib import Path
from typing import Any

from baseline.host import run_command
from build_runtime import image_check_command
from comfyui_upgrade import DEPENDENCY_FILES
from command_hints import command_hint, link_hint
from docker_bindings import inspect_recorded_bindings
from docker_endpoint import DockerEngine
from doctor import check_prepared, read_json, strata_weight_path
from exl3_artifacts import conversion_path
from launcher import (
    Recipe,
    comfyui_data_guard,
    comfyui_storage,
    discover_recipes,
    gpu_groups,
    local_selections,
    write_json_atomic,
)
from lifecycle_locks import data_guard, file_guard, trial_guard
from model_artifacts import artifact_path, file_info, source_bundle
from paths import data_home, runtime_prefix
from preparation_recovery import require_no_interrupted_jobs
from trial_process import retain_trial_guards, run_trial_process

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
    return output("sudo", "docker", *arguments)


def worktree(
    root: Path,
    key: str,
    names: tuple[str, ...] = (),
    runtime: str = "strata",
    *,
    update_reference: bool = True,
) -> Path:
    """Create a sibling trial or resume the matching worktree of this repository."""
    branch = f"{runtime}-{key}"
    path = root.with_name(f"{root.name}-{branch}")
    if path.exists():
        for directory in (path, root):
            if Path(output("git", "rev-parse", "--show-toplevel", cwd=directory)) != directory:
                raise ValueError(f"Expected a checkout at {directory}")
        git_dir = ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"]
        if (
            output(*git_dir, cwd=path) != output(*git_dir, cwd=root)
            or output("git", "branch", "--show-current", cwd=path) != branch
        ):
            raise ValueError(f"Another checkout occupies {path}")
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
            run_trial_process(["git", "worktree", "add", "-b", branch, str(path), "HEAD"], cwd=root)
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
            raise ValueError(f"Unsupported Strata layout: missing {name}")
    for name, target in [(TARGETS, "strata"), (VISION, "strata-vision")]:
        if not re.search(r"add_executable\(\s*" + target + r"\s", files[name], re.I):
            raise ValueError(f"Missing CMake target {target} in {name}")
    version = re.search(r"project\(\s*strata\s+VERSION\s+([\d.]+)\b", files[ENGINE], re.I)
    if not version:
        raise ValueError(f"Missing Strata project version in {ENGINE}")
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
            raise ValueError(f"Engine does not declare Boolean CMake option {key} in {tag}")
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
    if runtime == "comfyui":
        key = image.rsplit(":", 1)[1]
        path = candidate / "runtimes/comfyui/releases" / key / "container/versions.lock.json"
        verify_comfyui_image_lock(image_id, path.read_bytes())
        print(f"Checking image {image} ({image_id})", flush=True)
        run_trial_process(image_check_command(image_id, gpu_groups()))
        return image_id
    saved = output(
        "sudo",
        "docker",
        "run",
        "--rm",
        "--network=none",
        "--entrypoint",
        "cat",
        image_id,
        "/opt/build/versions.lock.json",
    )
    if json.loads(saved) != lock:
        raise ValueError(f"{image} already has different inputs; select a new image_suffix")
    print(f"Checking image {image} ({image_id})", flush=True)
    run_trial_process(image_check_command(image_id, gpu_groups()))
    return image_id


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
    if path.parts[:2] == ("runtimes", "comfyui") and path.name == "versions.lock.json":
        return json.dumps(value, indent=2) + "\n"
    return value


def matches_trial_file(path: Path, value: object) -> bool:
    if isinstance(value, str):
        return path.read_bytes() == value.encode("utf-8")
    contents: object = json.loads(path.read_text())
    return contents == value


def save_trial_file(path: Path, value: object) -> None:
    if not isinstance(value, str):
        save(path, value)
        return
    if path.exists() and matches_trial_file(path, value):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=path.parent, delete_on_close=False) as temporary:
        temporary.write(value.encode("utf-8"))
        temporary.close()
        Path(temporary.name).replace(path)


def stage_files(
    record: Path,
    prior: dict[str, Any],
    generated: dict[str, Any],
    candidate: Path,
    models: Path,
    names: list[str],
    *,
    metadata: dict[str, Any] | None = None,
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
    for name, value in generated.items():
        path = Path(name)
        if (
            path.is_absolute()
            or ".." in path.parts
            or (candidate / path).resolve() != candidate / path
        ):
            raise ValueError(f"Invalid candidate file: {name}")
        dest = candidate / name
        if (
            dest.exists()
            and not matches_trial_file(dest, trial_file_value(path, value))
            and (Path(name) not in manifests or dest.read_bytes() != (ROOT / name).read_bytes())
        ):
            raise ValueError(f"Conflicting candidate file: {dest}")
    save(record, {**prior, **state})
    for name, value in generated.items():
        save_trial_file(candidate / name, trial_file_value(Path(name), value))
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
        path.parent.mkdir(parents=True, exist_ok=True)
        write_json_atomic(path, value)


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


def selection_identity(recipe: Recipe) -> list[str]:
    return [
        recipe.runtime,
        recipe.image,
        *[
            hashlib.sha256(path.read_bytes()).hexdigest()
            for path in (
                recipe.runtime_directory / "container/versions.lock.json",
                recipe.directory / "config/models.lock.json",
            )
        ],
    ]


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
    print("The installed recipes still use this trial worktree until you reinstall from the merge.")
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
    print('\nWait for "using installed configuration (adopted build matches)" for each recipe.')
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
) -> None:
    with (
        trial_guard(runtime_prefix(), exclusive=False) as trial,
        retain_trial_guards(trial),
        ExitStack() as guards,
    ):
        manage_trial(key, delete, guards, runtime, verify_adoption=verify_adoption)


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


def manage_trial(
    key: str,
    delete: bool,
    guards: ExitStack,
    runtime: str,
    *,
    verify_adoption: Callable[[dict[str, Any], str], None] | None = None,
) -> None:
    record = trial_record(key, runtime)
    candidate = ROOT.with_name(f"{ROOT.name}-{runtime}-{key}")
    try:
        state = json.loads(record.read_text())
    except FileNotFoundError as error:
        if delete and not _directory_exists(candidate):
            return
        raise ValueError(f"Run the upgrade command for {key} first") from error
    models = data_home().resolve()
    if state["candidate"] != str(candidate) or state["models"] != str(models):
        raise ValueError("Use the checkout and model root that prepared this trial")
    pins = Path("runtimes") / runtime / "releases" / key
    files = state["files"]
    names = trial_names(files)
    manifests = {str(manifest_path(name)) for name in names}
    if not names or set(files) != expected_trial_files(pins, names):
        raise ValueError("Invalid trial record")
    image = files[str(pins / "runtime.json")]["image"]
    branch = f"{runtime}-{key}"
    if _directory_exists(candidate):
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
    previous_ids: dict[str, list[str]] = state.get("previous", {})
    if isinstance(previous_ids, list) and len(names) == 1:
        previous_ids = {names[0]: previous_ids}
    app = runtime_prefix() / "app"
    overlays = runtime_prefix() / "selections"
    if not delete:
        candidates = discover_recipes(candidate / "recipes", local=False)
        for name in names:
            check_ready_recipe(candidates[name], models)
        stamp = app / "VERSION"
        needs_artifact_helpers = (
            state.get("model_locks") and not (app / "scripts/model_artifacts.py").is_file()
        )
        if not stamp.exists() or read_json(stamp).get("version") != "2" or needs_artifact_helpers:
            if app.exists():
                installed = discover_recipes(app / "recipes", local=False)
                reference = discover_recipes(ROOT / "recipes", local=False)
                if any(
                    name not in reference
                    or selection_identity(recipe) != selection_identity(reference[name])
                    for name, recipe in installed.items()
                ):
                    raise ValueError(
                        "Installed runtime pins differ; review before refreshing the launcher"
                    )
            run_trial_process([sys.executable, str(ROOT / "scripts/install.py"), "install"])
    # Serialize selection changes with snapshot installation, after any installer subprocess.
    installation = guards.enter_context(
        file_guard(runtime_prefix().expanduser().resolve() / ".install.lock", exclusive=True)
    )
    if runtime == "comfyui" and not delete:
        stamp = app / "VERSION"
        if not stamp.is_file() or read_json(stamp).get("comfyui_data_guard") is not True:
            raise ValueError(
                command_hint(
                    "Refresh the installed launcher before adopting ComfyUI",
                    [sys.executable, str(ROOT / "scripts/install.py"), "install"],
                    stream=sys.stderr,
                )
            )
        if verify_adoption is None:
            raise ValueError("ComfyUI adoption requires a verified acceptance receipt")
    if runtime == "comfyui":
        comfyui = guards.enter_context(comfyui_data_guard(models, exclusive=True))
        guards.enter_context(retain_trial_guards(comfyui))
    data = guards.enter_context(data_guard(models, exclusive=True))
    guards.enter_context(retain_trial_guards(installation, data))
    require_no_interrupted_jobs(runtime_prefix().expanduser().resolve(), models)
    if not delete:
        if verify_adoption is not None:
            verify_adoption(state, image)
        if runtime != "comfyui":
            candidates = discover_recipes(candidate / "recipes", local=False)
            for name in names:
                check_ready_recipe(candidates[name], models)
    selections = {name: local_selections(name) for name in names}
    for stack in selections.values():
        if str(candidate) in stack and stack[-1] != str(candidate):
            raise ValueError("A newer trial is active; roll it back first")
    active = {name for name, stack in selections.items() if str(candidate) in stack}
    if not delete:
        installed = discover_recipes(app / "recipes")
        for name in names:
            if name in active:
                continue
            if stack := selections[name]:
                predecessor = Path(stack[-1]) / manifest_path(name)
                if installed[name].directory != predecessor.parents[1].resolve():
                    raise ValueError(
                        f"Cannot adopt {name}: restore {predecessor} or roll back the prior trial"
                    )
            identity = selection_identity(installed[name])
            if name in previous_ids and previous_ids[name] != identity:
                raise ValueError(f"The prior selection for {name} changed; review before adoption")
            previous_ids[name] = identity
        if runtime == "comfyui" and (inactive := sorted(set(names) - active)):
            snapshot_comfyui_users(models, key, installed, inactive)
        state["previous"] = previous_ids
        save(record, state)
        run_trial_process(["git", "add", "--", *files], cwd=candidate)
        if output("git", "diff", "--cached", "--name-only", cwd=candidate):
            run_trial_process(
                ["git", "commit", "-m", f"Select {runtime} {key} for {len(names)} local recipes"],
                cwd=candidate,
            )
        for name in names:
            if name not in active:
                save(overlays / (name + ".json"), [*selections[name], str(candidate)])
        print(f"Adopted {key} for {', '.join(names)}.")
        print_adoption_hints(candidate, branch)
        return

    # A published or installed default still owns its versioned preparation.
    for checkout in (ROOT, app):
        for path in (checkout / "recipes").glob("*/config/launch.json"):
            if json.loads(path.read_text()).get("runtime") == f"{runtime}/releases/{key}":
                raise ValueError(
                    f"{path} still selects {key}; revert the published selection first"
                )
    engine = DockerEngine.current(interactive=True)
    daemon = engine.identity()
    docker = engine.observe
    image_query = ("image", "ls", "--no-trunc", "-q", image)
    image_id = docker(*image_query)
    for ancestor in {image_id, state.get("image_id")} - {None, ""}:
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
    if image_id and runtime == "comfyui":
        lock = json.dumps(files[str(pins / "container/versions.lock.json")], indent=2) + "\n"
        verify_comfyui_image_lock(image_id, lock.encode("utf-8"), docker=docker)
    elif image_id:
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
    for name in sorted(active):
        stack = selections[name]
        previous_root = Path(stack[-2]) if len(stack) > 1 else app
        previous = discover_recipes(previous_root / "recipes", local=False)[name]
        if selection_identity(previous) != previous_ids.get(name):
            raise ValueError(f"The rollback target for {name} differs from the adopted predecessor")
        if previous.adapter == "comfyui":
            lock_path = previous.runtime_directory / "container/versions.lock.json"
            verify_comfyui_image_lock(previous.image, lock_path.read_bytes(), docker=docker)
        else:
            check_ready_recipe(previous, models, docker=docker)
    scopes = tuple(path for path in (candidate, *directories) if _directory_exists(path))
    if bindings := inspect_recorded_bindings(
        scopes, prefix=runtime_prefix().expanduser().resolve(), current=engine
    ):
        binding = bindings[0]
        raise ValueError(
            f"A container still mounts trial artifacts: {binding.container} ({binding.source})"
        )
    if engine.identity() != daemon or docker(*image_query) != image_id:
        raise ValueError("Docker daemon or trial image changed during rollback inspection")
    for name in sorted(active):
        save(overlays / (name + ".json"), selections[name][:-1])
    if _directory_exists(candidate):
        for name in files:
            tracked = output("git", "ls-files", "--", name, cwd=candidate)
            if tracked:
                run_trial_process(["git", "restore", "--", name], cwd=candidate)
            else:
                (candidate / name).unlink(missing_ok=True)
        run_trial_process(["git", "worktree", "remove", str(candidate)], cwd=ROOT)
    if image_id:
        if engine.identity() != daemon or docker(*image_query) != image_id:
            raise ValueError("Docker daemon or trial image changed before image removal")
        run_trial_process(engine.argv("image", "rm", image))
    for directory in directories:
        if _directory_exists(directory):
            shutil.rmtree(directory)
    if output("git", "branch", "--merged", "HEAD", "--list", branch):
        run_trial_process(["git", "branch", "-d", branch], cwd=ROOT)
    record.unlink()
    print(f"Removed trial {key}. Any unmerged adoption commit remains on {branch}.")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("tag", help="Upstream release tag, for example v0.2.18")
    parser.add_argument("--config", type=Path, default=ROOT / RUNTIME / "upgrade.json")
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument(
        "--adopt", action="store_true", help="Commit the pins and select this trial locally"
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

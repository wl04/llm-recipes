#!/usr/bin/env python3
"""Build a locked recipe runtime and optionally run its GPU smoke check."""

import argparse
import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

from baseline.host import repository_revision
from launcher import discover_recipes, file_sha256, gpu_access_args, gpu_groups, image_reference
from recipe_ids import canonical_recipe_id

ROOT = Path(__file__).resolve().parents[1]


def build_command(context: Path, base: str, image: str, max_jobs: int) -> list[str]:
    """Validate the build arguments and construct the Docker build command."""
    if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_./:-]*@sha256:[0-9a-f]{64}", base):
        raise ValueError("base_image must be pinned by SHA-256")
    if max_jobs < 1:
        raise ValueError("--max-jobs must be positive")
    return [
        "sudo",
        "docker",
        "build",
        "--progress=plain",
        "--build-arg",
        f"BASE_IMAGE={base}",
        "--build-arg",
        f"MAX_JOBS={max_jobs}",
        "--tag",
        image_reference(image),
        str(context),
    ]


def image_check_command(image_id: str, groups: list[int]) -> list[str]:
    """Run the image's built-in GPU check without mounting model files."""
    return ["sudo", "docker", "run", "--rm", *gpu_access_args(groups), image_reference(image_id)]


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
    context = runtime / "container"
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
        lock_path = pins / "container/versions.lock.json"
        contents = lock_path.read_bytes()
        digest = hashlib.sha256(contents).hexdigest()
        lock = json.loads(contents)
        revision = repository_revision(ROOT)
        descriptor = json.loads((pins / "runtime.json").read_text())
        image = descriptor["image"]
        if args.tag is not None:
            if not re.fullmatch(r"[\w][\w.-]{0,127}", args.tag, re.ASCII):
                raise ValueError("invalid Docker tag")
            if "@" in image:
                raise ValueError("a digest-pinned runtime image cannot be retagged with --tag")
            image = re.sub(r":[^/:]+$", "", image) + ":" + args.tag
        dependencies = None
        if args.runtime == "comfyui":
            if lock.get("build_inputs_sha256") and not (
                lock_path.with_name("requirements.lock").is_file()
            ):
                raise ValueError("The ComfyUI release is missing its requirements.lock")
            dependencies = comfyui_dependency_lock(
                lock_path.parent, context, lock["requirements_sha256"]
            )
        with tempfile.TemporaryDirectory() as temporary:
            if pins != runtime:
                context = shutil.copytree(
                    context,
                    Path(temporary) / "container",
                    ignore=shutil.ignore_patterns("__pycache__"),
                )
                (context / "versions.lock.json").write_bytes(contents)
                if dependencies is not None:
                    shutil.copyfile(dependencies, context / dependencies.name)
            if dependencies is not None:
                comfyui_dependency_lock(context, context, lock["requirements_sha256"])
                if (expected := lock.get("build_inputs_sha256")) and (
                    comfyui_build_fingerprint(context) != expected
                ):
                    raise ValueError("ComfyUI Docker build inputs differ from the selected lock")
            build = subprocess.run(
                build_command(context, lock["base_image"], image, args.max_jobs), check=False
            )
        if build.returncode:
            return build.returncode
        if file_sha256(lock_path) != digest:
            raise ValueError("runtime lock changed during the build")
        if dependencies is not None and file_sha256(dependencies) != lock["requirements_sha256"]:
            raise ValueError("requirements.lock changed during the build")
        inspection = subprocess.run(
            ["sudo", "docker", "image", "inspect", "--format", "{{.Id}}", image],
            check=True,
            text=True,
            stdout=subprocess.PIPE,
        )
        image_id = image_reference(inspection.stdout.strip())
        print(
            json.dumps(
                {
                    "image": image,
                    "image_id": image_id,
                    "checkout": revision,
                    "engine": descriptor["engine"],
                    "engine_version": descriptor.get("engine_version"),
                    "engine_source_version": descriptor.get("engine_source_version"),
                    "runtime_lock_sha256": digest,
                    "base_image": lock["base_image"],
                    "sources": lock.get("sources"),
                },
                indent=2,
            ),
            flush=True,
        )
        if args.check:
            return subprocess.run(
                image_check_command(image_id, gpu_groups()),
                check=False,
            ).returncode
    except (KeyError, OSError, ValueError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"build_runtime: {error}\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

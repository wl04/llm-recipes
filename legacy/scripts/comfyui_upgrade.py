"""Resolve ComfyUI releases against the selected AMD base and wheel overlay."""

import hashlib
import os
import re
import shutil
import subprocess
import tarfile
import tempfile
from pathlib import Path, PurePosixPath
from urllib import request

from build_runtime import comfyui_dependency_lock
from upstream_release import IncompatibleRelease

REPOSITORY = "Comfy-Org/ComfyUI"
FRAMEWORK = {"torch", "torchvision"}
DEPENDENCY_FILES = ("requirements.in", "requirements.lock")
NAME = r"[A-Za-z0-9]+(?:[._-][A-Za-z0-9]+)*"
UPSTREAM_REQUIREMENT = re.compile(
    rf"({NAME})(?:\s*(?:===|==|!=|<=|>=|<|>|~=)\s*[A-Za-z0-9.*+!_-]+"
    r"(?:\s*,\s*(?:===|==|!=|<=|>=|<|>|~=)\s*[A-Za-z0-9.*+!_-]+)*)?"
)
HASHED_REQUIREMENT = re.compile(
    rf"({NAME})==[A-Za-z0-9.+!_-]+(?:\s*;[^#@\\]+?)?"
    r"(?:\s+--hash=sha256:[0-9a-f]{64})+"
)


def source_requirements(revision: str) -> tuple[str, str]:
    """Hash the source archive and read only its top-level regular requirements file."""
    if not re.fullmatch(r"[0-9a-f]{40}", revision):
        raise ValueError("ComfyUI source must be pinned to a Git commit")
    with (
        tempfile.TemporaryFile() as archive,
        request.urlopen(
            f"https://codeload.github.com/{REPOSITORY}/tar.gz/{revision}", timeout=120
        ) as body,
    ):
        shutil.copyfileobj(body, archive)
        archive.seek(0)
        digest = hashlib.file_digest(archive, "sha256").hexdigest()
        archive.seek(0)
        with tarfile.open(fileobj=archive, mode="r:gz") as source:
            candidates = [
                member
                for member in source
                if len(path := PurePosixPath(member.name).parts) == 2
                and path[1] == "requirements.txt"
            ]
            if len(candidates) != 1 or not candidates[0].isfile() or candidates[0].size > 65536:
                raise ValueError("Expected one regular ComfyUI requirements.txt of at most 64 KiB")
            reader = source.extractfile(candidates[0])
            if reader is None:
                raise ValueError("ComfyUI release is missing requirements.txt")
            with reader:
                return digest, reader.read().decode("utf-8")


def requirement_lines(text: str) -> list[str]:
    return [line for row in text.splitlines() if (line := row.partition("#")[0].strip())]


def resolver_inputs(upstream: str, trusted: str) -> list[str]:
    """Accept ordinary index requirements and substitute only reviewed CPU wheel URLs."""
    wheel_pins = {
        name: line
        for line in requirement_lines(trusted)
        if " @ " in line and (name := line.split(" @ ")[0]) in FRAMEWORK
    }
    if wheel_pins.keys() != FRAMEWORK:
        raise ValueError("Missing reviewed CPU Torch and torchvision resolver pins")
    requirements: set[str] = set()
    for line in requirement_lines(upstream):
        match = UPSTREAM_REQUIREMENT.fullmatch(line)
        if not match:
            raise IncompatibleRelease(
                f"Unsupported ComfyUI requirement: {line!r}; review before upgrading"
            )
        name = re.sub(r"[-_.]+", "-", match[1]).lower()
        if name in FRAMEWORK:
            if line.lower() != name:
                raise IncompatibleRelease(
                    f"Review ComfyUI's new {name} constraint against the AMD image"
                )
        else:
            requirements.add(line)
    return [*sorted(wheel_pins.values()), *sorted(requirements)]


def validate_wheel_lock(text: str) -> None:
    rows = requirement_lines(re.sub(r"\\\r?\n", " ", text))
    if not rows:
        raise ValueError("ComfyUI wheel lock is empty")
    for row in rows:
        match = HASHED_REQUIREMENT.fullmatch(row)
        if not match or match[1].lower() in FRAMEWORK:
            raise ValueError("ComfyUI wheel lock must contain hashed pins and omit Torch/vision")


def compile_wheels(inputs: str, previous: str, python: str) -> tuple[str, str]:
    uv = shutil.which("uv")
    if not uv:
        raise ValueError("Install uv to resolve the changed ComfyUI Python requirements")
    env = {k: v for k, v in os.environ.items() if not k.startswith(("UV_", "PIP_"))}
    with tempfile.TemporaryDirectory(prefix="comfyui-resolver-") as temporary:
        root = Path(temporary)
        (root / "requirements.in").write_text(inputs, encoding="utf-8")
        (root / "requirements.lock").write_text(previous, encoding="utf-8")
        subprocess.run(
            [
                uv,
                "--no-config",
                "--no-cache",
                "pip",
                "compile",
                "requirements.in",
                "--python-version",
                python,
                "--python-platform",
                "x86_64-unknown-linux-gnu",
                "--no-python-downloads",
                "--default-index",
                "https://pypi.org/simple",
                "--only-binary",
                ":all:",
                "--generate-hashes",
                "--no-header",
                "--no-annotate",
                "--no-emit-package",
                "torch",
                "--no-emit-package",
                "torchvision",
                "--output-file",
                "requirements.lock",
                "--quiet",
            ],
            check=True,
            cwd=root,
            env=env,
        )
        result = (root / "requirements.lock").read_bytes().decode("utf-8")
    version = subprocess.check_output([uv, "--version"], text=True).strip()
    return result, version


def resolve_dependencies(
    upstream: str, selected: Path, shared: Path, digest: str, python: str
) -> tuple[dict[str, str], str | None]:
    """Keep an unchanged overlay byte-for-byte; compile only when requirements change."""
    new = resolver_inputs(upstream, (shared / "requirements.in").read_text(encoding="utf-8"))
    previous_lock = comfyui_dependency_lock(selected, shared, digest)
    previous = previous_lock.read_bytes().decode("utf-8")
    validate_wheel_lock(previous)
    previous_inputs = (previous_lock.parent / "requirements.in").read_bytes().decode("utf-8")
    if sorted(new) == sorted(requirement_lines(previous_inputs)):
        return {"requirements.in": previous_inputs, "requirements.lock": previous}, None
    inputs = "\n".join(new) + "\n"
    wheel_lock, version = compile_wheels(inputs, previous, python)
    validate_wheel_lock(wheel_lock)
    return {"requirements.in": inputs, "requirements.lock": wheel_lock}, version

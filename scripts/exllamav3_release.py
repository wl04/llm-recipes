"""Check the static ExLlamaV3 wheel contract against the selected ROCm image."""

import ast
import gzip
import hashlib
import operator
import re
import tarfile
import tempfile
import tomllib
import urllib.request
import zlib
from collections.abc import Callable
from pathlib import PurePosixPath
from typing import BinaryIO

from upstream_release import IncompatibleRelease

CHUNK_BYTES = 1024 * 1024
MAX_ARCHIVE_BYTES = 256 * CHUNK_BYTES
MAX_METADATA_BYTES = 128 * 1024
END_OF_TAR = bytes(2 * tarfile.BLOCKSIZE)
PROJECT_FILES = {"pyproject.toml", "setup.py"}
PACKAGE_NAME = r"[A-Za-z0-9](?:[A-Za-z0-9._-]*[A-Za-z0-9])?"
PLATFORM_MARKER = re.compile(
    r"""platform_system[ \t]*(?:==|!=)[ \t]*(['"])(?:Linux|Windows|Darwin)\1"""
)
PACKAGE_FILES = {"exllamav3/__init__.py", "src/exllamav3/__init__.py"}
COMPARATORS = {
    "<": operator.lt,
    "<=": operator.le,
    "==": operator.eq,
    "!=": operator.ne,
    ">=": operator.ge,
    ">": operator.gt,
}


type Version = tuple[int, int, int]
type Constraints = tuple[tuple[str, Version], ...]


def _copy_archive(read: Callable[[int], bytes], destination: BinaryIO) -> None:
    size = 0
    while chunk := read(CHUNK_BYTES):
        size += len(chunk)
        if size > MAX_ARCHIVE_BYTES:
            raise ValueError("ExLlamaV3 source archive exceeds the review size limit")
        destination.write(chunk)


def _archive_files(unpacked: BinaryIO) -> tuple[set[str], dict[str, str]]:
    paths: dict[PurePosixPath, bool] = {}
    metadata: dict[str, str] = {}
    root = None
    with tarfile.open(fileobj=unpacked, mode="r:") as archive:
        for member in archive:
            path = PurePosixPath(member.name)
            if (
                path.is_absolute()
                or ".." in path.parts
                or path.as_posix() != member.name
                or not path.parts
                or (len(path.parts) == 1 and not member.isdir())
                or not (member.isdir() or member.isfile())
            ):
                raise ValueError(f"Invalid ExLlamaV3 source archive member: {member.name!r}")
            root = path.parts[0] if root is None else root
            if path.parts[0] != root:
                raise ValueError("Invalid ExLlamaV3 source archive: expected a single source root")
            relative = PurePosixPath(*path.parts[1:])
            name = relative.as_posix()
            if relative in paths:
                raise ValueError(f"Invalid ExLlamaV3 source archive: duplicate path {name!r}")
            paths[relative] = member.isdir()
            if name in PACKAGE_FILES and not member.isfile():
                raise ValueError(f"Invalid ExLlamaV3 source archive: expected a regular {name}")
            if name not in PROJECT_FILES:
                continue
            if not member.isfile() or member.size > MAX_METADATA_BYTES:
                raise ValueError(
                    f"Cannot review ExLlamaV3 source metadata: expected a small regular {name}"
                )
            contents = archive.extractfile(member)
            if contents is None:
                raise ValueError(f"Invalid ExLlamaV3 source archive: missing file data for {name}")
            with contents:
                metadata[name] = contents.read().decode("utf-8")
        # tarfile stops at a bad later header as well as at EOF; require the actual terminator.
        unpacked.seek(archive.offset)
        if unpacked.read(len(END_OF_TAR)) != END_OF_TAR:
            raise ValueError("Invalid ExLlamaV3 source archive: missing tar terminator")
        while padding := unpacked.read(CHUNK_BYTES):
            if padding.strip(b"\0"):
                raise ValueError(
                    "Invalid ExLlamaV3 source archive: nonzero data after tar terminator"
                )
    if not paths:
        raise ValueError("Invalid ExLlamaV3 source archive: empty source tree")
    if any(not paths.get(parent, True) for path in paths for parent in path.parents):
        raise ValueError("Invalid ExLlamaV3 source archive: member nested under a file")
    return {path.as_posix() for path in paths}, metadata


def _read_archive(compressed: BinaryIO) -> tuple[set[str], dict[str, str]]:
    try:
        with tempfile.TemporaryFile() as unpacked:
            # Consume gzip to EOF before inspecting metadata, including the trailer checksum.
            with gzip.GzipFile(fileobj=compressed) as stream:
                _copy_archive(stream.read, unpacked)
            unpacked.seek(0)
            return _archive_files(unpacked)
    except (gzip.BadGzipFile, EOFError, tarfile.TarError, UnicodeDecodeError, zlib.error) as error:
        raise ValueError("Invalid ExLlamaV3 source archive") from error


def _legacy_project(setup: str | None) -> dict[str, object]:
    if setup is None:
        raise ValueError("Cannot verify ExLlamaV3 metadata: missing [project] and setup.py")
    tree = ast.parse(setup, filename="ExLlamaV3 setup.py")
    statements = tree.body[1:] if ast.get_docstring(tree) is not None else tree.body
    match statements:
        case [
            ast.ImportFrom(
                module="setuptools", names=[ast.alias(name="setup", asname=None)], level=0
            ),
            ast.Expr(value=ast.Call(func=ast.Name(id="setup"), args=[], keywords=keywords)),
        ] if all(kw.arg is not None for kw in keywords):
            pass
        case _:
            raise ValueError("Cannot verify ExLlamaV3 metadata: unsupported legacy setup.py")
    fields = {
        "name": "name",
        "python_requires": "requires-python",
        "install_requires": "dependencies",
        "extras_require": "optional-dependencies",
    }
    try:
        values = {kw.arg: ast.literal_eval(kw.value) for kw in keywords}
    except ValueError as error:
        raise ValueError("Cannot verify ExLlamaV3 metadata: setup.py has dynamic pins") from error
    if len(values) != len(keywords):
        raise ValueError("Invalid ExLlamaV3 source metadata: duplicate setup.py keywords")
    if "setup_requires" in values:
        _requirements(values["setup_requires"], "setup.py setup_requires")
    return {field: values[name] for name, field in fields.items() if name in values}


def _project_metadata(paths: set[str], files: dict[str, str]) -> dict[str, object]:
    if not files:
        raise IncompatibleRelease("ExLlamaV3 source lacks both pyproject.toml and setup.py")
    if not PACKAGE_FILES & paths:
        raise ValueError("Cannot verify ExLlamaV3 metadata: unsupported package layout")
    values = tomllib.loads(files["pyproject.toml"]) if "pyproject.toml" in files else {}
    if "build-system" in values:
        build = values["build-system"]
        if (
            not isinstance(build, dict)
            or build.get("build-backend")
            not in (
                None,
                "setuptools.build_meta",
                "setuptools.build_meta:__legacy__",
            )
            or "backend-path" in build
        ):
            raise ValueError("Cannot verify ExLlamaV3 metadata: unsupported build backend")
        _requirements(build.get("requires"), "build-system.requires")
    if "project" not in values and "setup.cfg" not in paths:
        return _legacy_project(files.get("setup.py"))
    if "setup.py" in files:
        ast.parse(files["setup.py"], filename="ExLlamaV3 setup.py")
    project = values.get("project")
    if not isinstance(project, dict):
        raise ValueError("Cannot verify ExLlamaV3 metadata: expected static project metadata")
    dynamic = project.get("dynamic", [])
    if not isinstance(dynamic, list) or any(not isinstance(field, str) for field in dynamic):
        raise ValueError("Cannot verify ExLlamaV3 metadata: invalid dynamic fields")
    if set(dynamic) & {"name", "requires-python", "dependencies", "optional-dependencies"}:
        raise ValueError("Cannot verify ExLlamaV3 metadata: dynamic project requirements")
    return project


def _version_tuple(text: str) -> Version:
    numbers = (*map(int, text.split(".")), 0, 0)
    return numbers[0], numbers[1], numbers[2]


def _constraints(rule: str, component: str) -> Constraints:
    constraints: list[tuple[str, Version]] = []
    for part in rule.split(","):
        match = re.fullmatch(r"[ \t]*(<=?|>=?|==|!=)[ \t]*([0-9]+(?:\.[0-9]+){0,2})[ \t]*", part)
        if match is None:
            raise ValueError(
                f"Unsupported ExLlamaV3 {component} constraint {rule!r}; review the source metadata"
            )
        constraints.append((match[1], _version_tuple(match[2])))
    return tuple(constraints)


def _matches(version: Version, constraints: Constraints) -> bool:
    return all(COMPARATORS[comparison](version, bound) for comparison, bound in constraints)


def _requirements(entries: object, field: str) -> tuple[tuple[str, Constraints, bool], ...]:
    if not isinstance(entries, (list, tuple)):
        raise ValueError(f"Invalid ExLlamaV3 {field}: expected a list of requirements")
    parsed = []
    for entry in entries:
        if not isinstance(entry, str):
            raise ValueError(f"Invalid ExLlamaV3 {field}: expected a requirement string")
        requirement, separator, marker = entry.partition(";")
        requirement = requirement.strip(" \t")
        package = re.match(r"[A-Za-z0-9._-]+", requirement)
        if (
            package is None
            or not re.fullmatch(PACKAGE_NAME, package[0])
            or (separator and not PLATFORM_MARKER.fullmatch(marker.strip(" \t")))
        ):
            raise ValueError(f"Unsupported ExLlamaV3 {field} requirement {entry!r}")
        name = package[0].lower()
        rule = requirement[package.end() :].strip(" \t")
        constraints = _constraints(rule, f"{field} ({name})") if rule else ()
        parsed.append((name, constraints, bool(separator)))
    return tuple(parsed)


def _torch_constraints(dependencies: object) -> Constraints:
    torch = [
        entry
        for entry in _requirements(dependencies, "project.dependencies")
        if entry[0] == "torch"
    ]
    if not torch:
        raise ValueError("Cannot verify ExLlamaV3 metadata: no static Torch requirement")
    if any(marked for _, _, marked in torch):
        raise ValueError(
            "Unsupported ExLlamaV3 project.dependencies: conditional Torch requirement"
        )
    return tuple(constraint for _, constraints, _ in torch for constraint in constraints)


def _verify_optional_requirements(groups: object) -> None:
    if not isinstance(groups, dict):
        raise ValueError("Invalid ExLlamaV3 project.optional-dependencies: expected named groups")
    for name, entries in groups.items():
        if not isinstance(name, str) or not re.fullmatch(PACKAGE_NAME, name):
            raise ValueError("Invalid ExLlamaV3 project.optional-dependencies group name")
        _requirements(entries, f"project.optional-dependencies.{name}")


def _verify_stack(project: dict[str, object], python: str, torch: str) -> None:
    name, requires_python = project.get("name"), project.get("requires-python")
    if not isinstance(name, str) or not isinstance(requires_python, str):
        raise ValueError("Cannot verify ExLlamaV3 metadata: missing project name or Python pins")
    if not re.fullmatch(PACKAGE_NAME, name):
        raise ValueError("Invalid ExLlamaV3 source metadata: malformed project name")
    if not re.fullmatch(r"[0-9]+\.[0-9]+", python) or not re.fullmatch(
        r"[0-9]+\.[0-9]+\.[0-9]+", torch
    ):
        raise ValueError("Cannot verify the selected ExLlamaV3 base image versions")
    constraints = _constraints(requires_python, "Python")
    torch_constraints = _torch_constraints(project.get("dependencies"))
    _verify_optional_requirements(project.get("optional-dependencies", {}))
    major, minor, _ = _version_tuple(python)
    # No patch version is recorded in the base lock. A comparison can change only at a bound
    # or immediately after it; use one patch in each such interval without guessing the patch.
    patches = {0} | {
        patch + step
        for _, (x, y, patch) in constraints
        if (x, y) == (major, minor)
        for step in (0, 1)
    }
    compatible = {_matches((major, minor, patch), constraints) for patch in patches}
    if len(compatible) != 1:
        raise ValueError(
            f"Cannot verify ExLlamaV3 Python constraint {requires_python!r} for minor {python}"
        )
    if name.lower() != "exllamav3":
        raise IncompatibleRelease(f"Expected an exllamav3 wheel, found project {name!r}")
    if True not in compatible:
        raise IncompatibleRelease(f"Python {python} does not satisfy {requires_python}")
    if not _matches(_version_tuple(torch), torch_constraints):
        raise IncompatibleRelease(f"Torch {torch} does not satisfy the declared Torch constraints")


def inspect_source_archive(url: str, python: str, torch: str) -> str:
    """Return the hash of the reviewed archive; never execute or extract upstream code."""
    with tempfile.TemporaryFile() as archive:
        with urllib.request.urlopen(url, timeout=120) as source:
            _copy_archive(source.read, archive)
        archive.seek(0)
        checksum = hashlib.file_digest(archive, "sha256").hexdigest()
        archive.seek(0)
        paths, files = _read_archive(archive)
    try:
        _verify_stack(_project_metadata(paths, files), python, torch)
    except (SyntaxError, tomllib.TOMLDecodeError) as error:
        raise ValueError(f"Invalid ExLlamaV3 source metadata: {error}") from error
    return checksum

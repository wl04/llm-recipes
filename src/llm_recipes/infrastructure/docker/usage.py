"""Limit inspection of other containers to immutable IDs and mount sources."""

import re
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.domain.json_input import decode

CONTAINER = "[{{json .Id}},{{json .Image}},{{json .Mounts}}]"
IMAGE = "[{{json .Id}},{{json .RepoTags}},{{json .RepoDigests}}]"


def require_untagged(text: str, image: str) -> None:
    result = decode(text.encode())
    if (
        not isinstance(result, list)
        or len(result) != 3
        or result[0] != image
        or any(values not in ([], None) for values in result[1:])
    ):
        raise Problem(Reason.BLOCKED, "Image references changed or external tags exist", image)


def _overlaps(source: str, target: Path, objects: frozenset[tuple[int, int]]) -> bool:
    path = Path(source)
    if path.anchor != "/" or ".." in path.parts or not source.isprintable():
        raise Problem(Reason.BLOCKED, "Unknown Docker mount source")
    try:
        for candidate in (path, path.resolve()):
            if candidate.is_relative_to(target) or target.is_relative_to(candidate):
                return True
        # Check bind aliases of sealed descendants and ancestors.
        for component in (path, *path.parents):
            stamp = component.stat()
            if (stamp.st_dev, stamp.st_ino) in objects:
                return True
        return any(parent.samefile(path) for parent in target.parents)
    except OSError as exc:
        raise Problem(Reason.BLOCKED, "Cannot rule out a mounted path alias") from exc


def require_unused(
    text: str,
    container: str,
    image: str,
    path: Path | None,
    objects: frozenset[tuple[int, int]],
) -> None:
    result = decode(text.encode())
    if (
        not isinstance(result, list)
        or len(result) != 3
        or result[0] != container
        or not isinstance(result[1], str)
        or not re.fullmatch("sha256:[0-9a-f]{64}", result[1])
        or not isinstance(result[2], list)
    ):
        raise Problem(Reason.BLOCKED, "Cannot confirm Docker container identity", container)
    if image == result[1]:
        raise Problem(Reason.BLOCKED, f"Image used by container {container}")
    if path is None:
        return
    for mount in result[2]:
        if not isinstance(mount, dict) or mount.get("Type") not in ("bind", "volume", "tmpfs"):
            raise Problem(Reason.BLOCKED, f"Unrecognized mount in container {container}")
        if mount["Type"] == "tmpfs":
            continue
        source = mount.get("Source")
        if not isinstance(source, str):
            raise Problem(Reason.BLOCKED, f"Unknown mount source in container {container}")
        if _overlaps(source, path, objects):
            raise Problem(Reason.BLOCKED, f"Storage used by container {container}")

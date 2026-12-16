"""Stage runtime bundles with an exact, launcher-reviewed file inventory."""

import hashlib
import os
import stat
from collections.abc import Iterable
from pathlib import Path

from llm_recipes.application.runtimes.bundles import MANIFEST, Bundle, Input, parse_manifest
from llm_recipes.domain.contracts import Problem, Reason


def reviewed_manifest(source: Path, manifest: bytes, platform: str) -> Bundle:
    return parse_manifest(source, manifest, hashlib.sha256(manifest).hexdigest(), platform)


def _read(source: Path, item: Input, name: str) -> bytes:
    fd = os.open(source / item.path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as stream:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise Problem(Reason.INVALID, f"Expected a regular {name} release input", item.path)
        raw = stream.read(item.size + 1)
    if len(raw) != item.size or hashlib.sha256(raw).hexdigest() != item.sha256:
        raise Problem(Reason.CHANGED, f"Unexpected {name} release input", item.path)
    return raw


def _inputs(
    source: Path, target: Path, name: str, platform: str, manifests: Iterable[bytes]
) -> tuple[Bundle, dict[str, tuple[bytes, int]]]:
    for manifest in manifests:
        bundle = reviewed_manifest(target, manifest, platform)
        try:
            contents = {item.path: (_read(source, item, name), item.mode) for item in bundle.files}
        except Problem as exc:
            if exc.reason is not Reason.CHANGED:
                raise
            continue
        return bundle, {**contents, MANIFEST: (manifest, 0o644)}
    raise Problem(Reason.CHANGED, f"{name} inputs do not match a reviewed release")


def stage_reviewed(
    source: Path, target: Path, *, name: str, platform: str, manifests: Iterable[bytes]
) -> Bundle:
    """Write files only after validating one complete reviewed inventory."""
    source, target = source.absolute(), target.absolute()
    try:
        if source.resolve(strict=True) != source or target.resolve(strict=True) != target:
            raise Problem(Reason.INVALID, f"Stage {name} using physical directories")
        if any(target.iterdir()):
            raise Problem(Reason.CONFLICT, f"Expected an empty {name} staging directory")
        bundle, contents = _inputs(source, target, name, platform, manifests)
        for filename, (raw, mode) in contents.items():
            with (target / filename).open("xb") as output:
                output.write(raw)
                os.fchmod(output.fileno(), mode)
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, f"Missing {name} staging directory or input") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, f"Cannot stage {name} release inputs") from exc
    return bundle

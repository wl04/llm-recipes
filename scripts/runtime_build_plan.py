"""Read-only standalone runtime planning and the portable approval closure."""

import hashlib
import json
import re
import subprocess
import tempfile
from dataclasses import dataclass, replace
from pathlib import Path

import upgrade_runtime
from build_runtime import (
    BuildPlan,
    FrozenBuildInput,
    build_command,
    build_fingerprint,
    freeze_build_inputs,
    plan_build,
)
from comfyui_upgrade import DEPENDENCY_FILES
from trial_registry import git_common_directory

ADAPTERS = {"comfyui": "comfyui", "exllamav3-tabbyapi": "tabbyapi", "strata": "strata"}
FAMILIES = tuple(ADAPTERS)
MAX_PLAN_BYTES = 8 * 1024 * 1024
VERSIONS = "versions.lock.json"


def _json(contents: object) -> bytes:
    return json.dumps(contents, sort_keys=True, ensure_ascii=True).encode()


def _object(contents: bytes) -> dict[str, object]:
    value = json.loads(contents)
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object in runtime build inputs")
    return value


def _string(value: object) -> str:
    if not isinstance(value, str) or not value:
        raise ValueError("Expected a nonempty string in runtime build inputs")
    return value


def _canonical(value: object) -> Path:
    path = Path(_string(value))
    if not path.is_absolute() or path.resolve() != path or str(path) != value:
        raise ValueError(f"Expected a canonical runtime build path: {path}")
    return path


def _digest(contents: bytes) -> str:
    return hashlib.sha256(contents).hexdigest()


def _variant(value: str) -> str:
    if value != "default" and not re.fullmatch(r"v[0-9][A-Za-z0-9.-]*", value):
        raise ValueError("Expected default or a tracked runtime release ID")
    return value


@dataclass(frozen=True)
class BuildSource:
    checkout: Path
    registry: Path
    commit: str


def _git(source: Path, *args: str) -> bytes:
    return subprocess.check_output(
        ["git", "--no-optional-locks", "-C", str(source), *args], timeout=15
    )


def source_identity(source: Path) -> BuildSource:
    """Read a specific checkout identity, not merely the worktree's common registry."""
    checkout = source.expanduser().resolve(strict=True)
    reported = Path(_git(checkout, "rev-parse", "--show-toplevel").decode().strip())
    if reported != checkout:
        raise ValueError(f"Expected a source checkout root, not {checkout}")
    commit = _git(checkout, "rev-parse", "HEAD").decode().strip()
    return BuildSource(checkout, git_common_directory(checkout), commit)


def _read_installation_stamp(application: Path) -> bytes:
    stamp = application / "VERSION"
    if stamp.resolve() != stamp or not stamp.is_file():
        raise ValueError("Missing or redirected VERSION")
    return stamp.read_bytes()


def installed_source_checkout(application: Path) -> Path | None:
    """Suggest the recorded checkout without authorizing a build or invoking Git."""
    try:
        values = _object(_read_installation_stamp(application))
        checkout = _canonical(values.get("source_checkout"))
        return checkout if (checkout / ".git").exists() else None
    except OSError, RuntimeError, ValueError:
        return None


class BuildInstallationError(ValueError):
    """Describe an unusable installation without exposing command authority."""

    def __init__(self, message: str, summary: str, *, can_review_build: bool = False) -> None:
        super().__init__(message)
        self.summary = summary
        self.can_review_build = can_review_build


def _installation_stamp(prefix: Path, source: BuildSource) -> str | None:
    app = prefix / "app"
    if not app.exists() and not app.is_symlink():
        return None
    try:
        contents = _read_installation_stamp(app)
        values = _object(contents)
    except (OSError, ValueError) as error:
        raise BuildInstallationError(
            f"Cannot verify installed source at {app}: {error}",
            "The installation record could not be read. Check or repair the installation.",
        ) from error
    if values.get("repo_dirty") is not False:
        reason = "The launcher was installed from a source checkout that was not clean."
    elif values.get("source_checkout") != str(source.checkout):
        reason = "The launcher was installed from a different checkout."
    elif values.get("trial_registry") != str(source.registry):
        reason = "The launcher was installed with a different Git registry."
    elif values.get("repo_commit") != source.commit:
        reason = "The installed launcher is from a different source commit."
    else:
        return _digest(contents)
    raise BuildInstallationError(
        f"Cannot verify installed source at {app}: {reason} "
        f"Approved source: {source.commit} ({source.checkout}); "
        f"installed source: {values.get('repo_commit')} ({values.get('source_checkout')}). "
        f"Approved Git registry: {source.registry}; installed: {values.get('trial_registry')}.",
        reason,
        can_review_build=values.get("repo_dirty") is False,
    )


def verify_build_source(plan: RuntimeBuildPlan) -> None:
    """Require the checkout and installed snapshot bound to the preview."""
    if source_identity(plan.source.checkout) != plan.source:
        raise ValueError("Runtime build source checkout, registry or commit changed")
    if _installation_stamp(plan.prefix, plan.source) != plan.installation_stamp:
        raise ValueError("Runtime build installation changed; inspect a fresh plan")


def bind_trial_installation(plan: RuntimeBuildPlan) -> RuntimeBuildPlan:
    """Allow first installation for handoff, but never substitute an existing reviewed snapshot."""
    stamp = _installation_stamp(plan.prefix, plan.source)
    if stamp is None:
        raise BuildInstallationError(
            "Install the approved source checkout into this prefix before attaching",
            "The build has no launcher installation at its prefix.",
        )
    if plan.installation_stamp not in (None, stamp):
        raise BuildInstallationError(
            "The installed snapshot differs from the approved build",
            "The launcher has been reinstalled since this build was approved.",
            can_review_build=True,
        )
    return replace(plan, installation_stamp=stamp)


@dataclass(frozen=True)
class RuntimeBuildPlan:
    """Immutable input bytes, resolution evidence and scope approved together."""

    source: BuildSource
    prefix: Path
    installation_stamp: str | None
    family: str
    variant: str
    release: str
    latest: bool
    rocm: str | None
    pytorch: str | None
    rejected_releases: tuple[str, ...]
    held_components: tuple[str, ...]
    max_jobs: int
    source_inputs: str
    descriptor: bytes
    inputs: tuple[FrozenBuildInput, ...]

    def __post_init__(self) -> None:
        if self.family not in FAMILIES:
            raise ValueError(f"Unknown runtime family: {self.family}")
        _variant(self.variant)
        _variant(self.release)
        if type(self.latest) is not bool or type(self.max_jobs) is not int:
            raise ValueError("Invalid runtime build options")
        if not self.latest and (
            self.variant != self.release
            or self.rejected_releases
            or self.rocm is not None
            or self.pytorch is not None
        ):
            raise ValueError("Exact runtime builds cannot carry upstream resolution options")
        paths = {entry.relative: entry for entry in self.inputs}
        if len(paths) != len(self.inputs) or tuple(paths) != tuple(sorted(paths)):
            raise ValueError("Unordered or duplicate build inputs")
        for name, entry in paths.items():
            path = Path(name)
            if path.is_absolute() or ".." in path.parts or name != path.as_posix():
                raise ValueError(f"Invalid build input path: {name}")
            if type(entry.mode) is not int or not 0 <= entry.mode <= 0o777:
                raise ValueError(f"Invalid build input mode: {name}")
            parent = paths.get(path.parent.as_posix())
            if parent is None or parent.contents is not None:
                raise ValueError(f"Missing build input directory for {name}")
        if (dockerfile := paths.get("Dockerfile")) is None or dockerfile.contents is None:
            raise ValueError("Missing Dockerfile")
        if _object(self.descriptor).get("adapter") != ADAPTERS[self.family]:
            raise ValueError("Runtime descriptor does not match the runtime family")
        build_command(Path("."), self.base_image, self.image, self.max_jobs)

    @property
    def versions(self) -> bytes:
        for entry in self.inputs:
            if entry.relative == VERSIONS and entry.contents is not None:
                return entry.contents
        raise ValueError("Missing runtime version lock")

    @property
    def base_image(self) -> str:
        return _string(_object(self.versions).get("base_image"))

    @property
    def image(self) -> str:
        return _string(_object(self.descriptor).get("image"))

    @property
    def build_inputs(self) -> str:
        return build_fingerprint(
            self.descriptor,
            self.versions,
            {i.relative: (i.digest, i.mode, i.contents is None) for i in self.inputs},
        )

    def review(self) -> dict[str, object]:
        """Supply a human-sized review without displaying the Docker context bytes."""
        descriptor = _object(self.descriptor)
        return {
            "checkout": str(self.source.checkout),
            "registry": str(self.source.registry),
            "source_commit": self.source.commit,
            "prefix": str(self.prefix),
            "family": self.family,
            "variant": self.variant,
            "release": self.release,
            "selection": "latest-compatible" if self.latest else "exact",
            "upstream_ref": descriptor.get(
                "engine_source_version", descriptor.get("engine_version")
            ),
            "rejected_releases": list(self.rejected_releases),
            "held_components": list(self.held_components),
            "base_image": self.base_image,
            "pins": _object(self.versions),
            "descriptor_image_not_published": self.image,
            "build_inputs_sha256": self.build_inputs,
            "resources": {
                "platform": "linux/amd64",
                "max_jobs": self.max_jobs,
                "requires": [
                    "Docker with build support",
                    "sudo credentials",
                    "network for pinned inputs",
                    "disk for the base image, build cache and output",
                    "RAM for build parallelism",
                ],
                "requires_gpu_or_models": False,
            },
        }

    def _closure(self) -> dict[str, object]:
        return {
            "checkout": str(self.source.checkout),
            "registry": str(self.source.registry),
            "commit": self.source.commit,
            "prefix": str(self.prefix),
            "installation_stamp": self.installation_stamp,
            "family": self.family,
            "variant": self.variant,
            "release": self.release,
            "latest": self.latest,
            "rocm": self.rocm,
            "pytorch": self.pytorch,
            "rejected_releases": list(self.rejected_releases),
            "held_components": list(self.held_components),
            "max_jobs": self.max_jobs,
            "source_inputs": self.source_inputs,
            "descriptor": self.descriptor.hex(),
            "inputs": [
                [i.relative, i.mode, None if i.contents is None else i.contents.hex()]
                for i in self.inputs
            ],
        }

    @property
    def fingerprint(self) -> str:
        return _digest(_json(self._closure()))

    def to_json(self) -> bytes:
        return _json(
            {
                "schema": 1,
                "plan_sha256": self.fingerprint,
                "review": self.review(),
                "plan": self._closure(),
            }
        )

    @classmethod
    def from_json(cls, contents: bytes) -> RuntimeBuildPlan:
        """Decode a saved preview and reject inconsistent closure or review data."""
        if len(contents) > MAX_PLAN_BYTES:
            raise ValueError("Runtime build preview is too large")
        envelope = _object(contents)
        fields = envelope.get("plan")
        if (
            type(envelope.get("schema")) is not int
            or envelope["schema"] != 1
            or not isinstance(fields, dict)
        ):
            raise ValueError("Unsupported runtime build plan")
        try:
            plan = cls(
                BuildSource(
                    _canonical(fields["checkout"]),
                    _canonical(fields["registry"]),
                    _string(fields["commit"]),
                ),
                _canonical(fields["prefix"]),
                _optional_string(fields["installation_stamp"]),
                _string(fields["family"]),
                _string(fields["variant"]),
                _string(fields["release"]),
                fields["latest"],
                _optional_string(fields["rocm"]),
                _optional_string(fields["pytorch"]),
                _strings(fields["rejected_releases"]),
                _strings(fields["held_components"]),
                fields["max_jobs"],
                _string(fields["source_inputs"]),
                bytes.fromhex(_string(fields["descriptor"])),
                _inputs(fields["inputs"]),
            )
        except (KeyError, TypeError) as error:
            raise ValueError("Invalid runtime build plan") from error
        if (
            envelope.get("plan_sha256") != plan.fingerprint
            or _json(envelope.get("review")) != _json(plan.review())
            or _json(fields) != _json(plan._closure())
        ):
            raise ValueError("Runtime build approval does not match its preview")
        return plan


def _optional_string(value: object) -> str | None:
    return None if value is None else _string(value)


def _strings(value: object) -> tuple[str, ...]:
    if not isinstance(value, list):
        raise ValueError("Expected a list of review entries")
    return tuple(_string(item) for item in value)


def _inputs(value: object) -> tuple[FrozenBuildInput, ...]:
    if not isinstance(value, list):
        raise ValueError("Expected a list of Docker context entries")
    result = []
    for row in value:
        if not isinstance(row, list) or len(row) != 3 or type(row[1]) is not int:
            raise ValueError("Invalid Docker context entry")
        contents = None if row[2] is None else bytes.fromhex(row[2])
        result.append(FrozenBuildInput(_string(row[0]), row[1], contents))
    return tuple(result)


def _tracked_plan(source: BuildSource, family: str, variant: str, max_jobs: int) -> BuildPlan:
    if family not in FAMILIES:
        raise ValueError(f"Unknown runtime family: {family}")
    runtime = source.checkout / "runtimes" / family
    pins = runtime if _variant(variant) == "default" else runtime / "releases" / variant
    selected = [runtime / "container", pins / "runtime.json", pins / "container"]
    paths = sorted({str(path.relative_to(source.checkout)) for path in selected})
    tree = _git(source.checkout, "ls-tree", "-rz", source.commit, "--", *paths)
    tracked = {}
    for line in tree.rstrip(b"\0").split(b"\0") if tree else ():
        header, _, name = line.partition(b"\t")
        mode, kind, blob = header.split()
        if kind == b"blob" and mode in {b"100644", b"100755"}:
            tracked[source.checkout / name.decode()] = (mode, blob.decode())
    plan = plan_build(runtime, pins, max_jobs=max_jobs)
    sources = {i.source for i in plan.inputs if not i.directory} | {pins / "runtime.json"}
    # Include dependency recipe inputs used by lookup even when the release uses the shared lock.
    if family == "comfyui":
        sources.update(
            {
                runtime / "container/requirements.in",
                next(i.source for i in plan.inputs if i.relative == "requirements.lock").with_name(
                    "requirements.in"
                ),
            }
        )
    if not sources <= tracked.keys() or any(
        path not in sources and path.is_relative_to(runtime / "container") and not path.is_file()
        for path in tracked
    ):
        raise ValueError("Runtime build inputs must come from the tracked checkout")
    for path in sources:
        mode, expected_blob = tracked[path]
        if (
            path.resolve() != path
            or (bool(path.stat().st_mode & 0o111) != (mode == b"100755"))
            or _git(source.checkout, "hash-object", "--no-filters", str(path)).decode().strip()
            != expected_blob
        ):
            raise ValueError(f"Runtime build inputs changed from the tracked checkout: {path}")
    return plan


def _held(baseline: BuildPlan, resolved: bytes) -> tuple[str, ...]:
    before, after = _object(baseline.versions), _object(resolved)
    held = [
        name
        for name in (
            "base_image",
            "python_version",
            "torch_version",
            "torchvision_version",
            "engine_options",
        )
        if name in before and before[name] == after.get(name)
    ]
    sources, other = before.get("sources"), after.get("sources")
    if isinstance(sources, dict) and isinstance(other, dict):
        held.extend(name for name, pin in sources.items() if pin == other.get(name))
    return tuple(sorted(held))


def plan_exact_build(
    checkout: Path, prefix: Path, family: str, release: str, *, max_jobs: int = 4
) -> RuntimeBuildPlan:
    """Plan the exact tracked family base or release, without upstream lookup."""
    source = source_identity(checkout)
    prefix = prefix.expanduser().resolve()
    stamp = _installation_stamp(prefix, source)
    baseline = _tracked_plan(source, family, release, max_jobs)
    plan = RuntimeBuildPlan(
        source,
        prefix,
        stamp,
        family,
        release,
        release,
        False,
        None,
        None,
        (),
        _held(baseline, baseline.versions),
        max_jobs,
        baseline.fingerprint,
        baseline.descriptor,
        freeze_build_inputs(baseline),
    )
    validate_runtime_build(plan)
    return plan


def plan_latest_build(
    checkout: Path,
    prefix: Path,
    family: str,
    variant: str,
    *,
    rocm: str | None = None,
    pytorch: str | None = None,
    max_jobs: int = 4,
) -> RuntimeBuildPlan:
    """Resolve against explicit tracked build pins without inspecting recipes or a model root."""
    source = source_identity(checkout)
    prefix = prefix.expanduser().resolve()
    stamp = _installation_stamp(prefix, source)
    baseline = _tracked_plan(source, family, variant, max_jobs)
    release, lock, descriptor, dependencies, rejected = upgrade_runtime.resolve_latest_runtime(
        source.checkout,
        family,
        baseline.pins,
        ADAPTERS[family],
        baseline.image,
        rocm,
        pytorch,
    )
    # The existing planner verifies generated ComfyUI dependency and shared-context digests.
    with tempfile.TemporaryDirectory(prefix="llm-recipes-build-preview-") as temporary:
        pins = Path(temporary).resolve()
        container = pins / "container"
        container.mkdir()
        (pins / "runtime.json").write_bytes(_json(descriptor))
        (container / VERSIONS).write_bytes(_json(lock))
        if set(dependencies) != (set(DEPENDENCY_FILES) if family == "comfyui" else set()):
            raise ValueError("Unexpected generated dependency inputs")
        for name, text in dependencies.items():
            (container / name).write_bytes(text.encode())
        generated = plan_build(baseline.runtime, pins, max_jobs=max_jobs)
        inputs = tuple(
            FrozenBuildInput(entry.relative, entry.mode, dependencies[entry.relative].encode())
            if entry.relative in dependencies
            else entry
            for entry in freeze_build_inputs(generated)
        )
    plan = RuntimeBuildPlan(
        source,
        prefix,
        stamp,
        family,
        variant,
        release,
        True,
        rocm,
        pytorch,
        rejected,
        _held(baseline, generated.versions),
        max_jobs,
        baseline.fingerprint,
        generated.descriptor,
        inputs,
    )
    validate_runtime_build(plan)
    return plan


def validate_runtime_build(plan: RuntimeBuildPlan) -> None:
    """Revalidate the preview against local scope and tracked bytes, without re-resolving."""
    verify_build_source(plan)
    baseline = _tracked_plan(plan.source, plan.family, plan.variant, plan.max_jobs)
    if baseline.fingerprint != plan.source_inputs or plan.held_components != _held(
        baseline, plan.versions
    ):
        raise ValueError("Runtime build inputs changed; inspect a fresh plan")
    mutable = {VERSIONS} if plan.latest else set()
    if plan.latest and plan.family == "comfyui":
        mutable.update(DEPENDENCY_FILES)
        lock = _object(plan.versions)
        entries = {entry.relative: entry.contents for entry in plan.inputs}
        for name, key in zip(
            DEPENDENCY_FILES, ("requirements_input_sha256", "requirements_sha256"), strict=True
        ):
            contents = entries.get(name)
            if contents is None or _digest(contents) != lock.get(key):
                raise ValueError(f"Approved dependency digest differs for {name}")
    reviewed = {i.relative: i for i in plan.inputs}
    if (
        reviewed.keys() != {i.relative for i in baseline.inputs}
        or any(
            i.relative not in mutable
            and (
                i.sha256 != reviewed[i.relative].digest
                or i.mode != reviewed[i.relative].mode
                or i.directory != (reviewed[i.relative].contents is None)
            )
            for i in baseline.inputs
        )
        or (not plan.latest and plan.descriptor != baseline.descriptor)
    ):
        raise ValueError("Approved closure differs from the tracked runtime build inputs")

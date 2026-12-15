"""Creation evidence and guarded retirement of generated candidate-test trials."""

import hashlib
import json
import os
import stat
import subprocess
import sys
from contextlib import ExitStack
from dataclasses import dataclass, replace
from pathlib import Path

from docker_bindings import inspect_recorded_bindings
from docker_endpoint import DockerEngine
from launcher import comfyui_data_guard, discover_recipes, instance_name
from lifecycle_locks import conflicting_flock, data_guard, require_data_root
from preparation_recovery import iter_jobs, require_no_interrupted_jobs
from private_records import MAX_METADATA_BYTES, read_bounded_record, replace_private_record
from removal_entries import has_safe_directory_permissions
from removal_mounts import require_unmounted_paths
from runtime_build_jobs import BuildJob, BuildScope, read_successful_runtime_build
from runtime_build_plan import review_trial_installation
from runtime_candidate_tests import (
    CANDIDATE_TEST_JOURNAL,
    CandidateTestAttempt,
    CandidateTestBatch,
)
from runtime_selection import read_selection
from runtime_trial_cli import AttachedTrial
from runtime_trial_status import installed_trial_attachment
from upgrade_strata import check_trial_worktree, manifest_path


def _exists(path: Path) -> bool:
    try:
        path.lstat()
    except FileNotFoundError:
        return False
    return True


def _parse(raw: bytes) -> dict[str, object]:
    try:
        value = json.loads(raw)
    except json.JSONDecodeError as error:
        raise ValueError("Malformed trial evidence") from error
    if not isinstance(value, dict):
        raise ValueError("Expected a trial evidence object")
    return value


def _git(root: Path, *args: str) -> bytes:
    return subprocess.run(
        ["git", "--no-optional-locks", "-C", str(root), *args],
        capture_output=True,
        check=True,
        timeout=30,
    ).stdout


def _write(path: Path, content: bytes) -> None:
    if path.parent.resolve(strict=True) != path.parent:
        raise ValueError(f"Redirected trial directory: {path.parent}")
    directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        replace_private_record(directory, path.name, content)
    finally:
        os.close(directory)


def _private(path: Path, info: os.stat_result) -> bool:
    if info.st_uid != os.geteuid() or info.st_mode & stat.S_IWOTH:
        return False
    if not info.st_mode & stat.S_IWGRP:
        return True
    # Git can inherit umask 002 inside an owner-only checkout hierarchy.
    for parent in path.parents:
        ancestor = parent.lstat()
        if not stat.S_ISDIR(ancestor.st_mode) or ancestor.st_uid != os.geteuid():
            return False
        if has_safe_directory_permissions(ancestor) and not ancestor.st_mode & 0o011:
            return True
    return False


def _directory(path: Path) -> tuple[int, int, int]:
    info = path.lstat()
    if not stat.S_ISDIR(info.st_mode) or not _private(path, info):
        raise ValueError(f"Cannot confirm private trial directory: {path}")
    return info.st_dev, info.st_ino, info.st_mode


def _file(path: Path) -> tuple[int, int, int, int, str]:
    info = path.lstat()
    if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or not _private(path, info):
        raise ValueError(f"Cannot confirm private trial file: {path}")
    with path.open("rb") as stream:
        digest = hashlib.file_digest(stream, "sha256").hexdigest()
    return info.st_dev, info.st_ino, info.st_mode, info.st_ctime_ns, digest


def _receipt(trial: AttachedTrial) -> Path:
    scope = BuildScope(trial.plan.source.checkout, trial.plan.prefix)
    return trial.job.attempt_directory(scope) / f"trial-{trial.key}.json"


def _admin(trial: AttachedTrial) -> Path:
    return trial.plan.source.registry / "worktrees" / trial.candidate.name


def _generated(trial: AttachedTrial) -> tuple[Path, ...]:
    return tuple(trial.candidate / name for name in trial.files())


def _snapshot(trial: AttachedTrial) -> tuple[dict[str, str], int]:
    """Include ignored files, empty directories and Git administration, not just Git status."""
    root, admin = trial.candidate, _admin(trial)
    if root.resolve(strict=True) != root or admin.resolve(strict=True) != admin:
        raise ValueError("Redirected trial worktree or Git administration")
    check_trial_worktree(trial.plan.source.checkout, root, f"{trial.plan.family}-{trial.key}")
    if (
        _git(root, "rev-parse", "HEAD").decode().strip() != trial.verification_commit
        or Path(_git(root, "rev-parse", "--absolute-git-dir").decode().strip()) != admin
        or _git(root, "diff", "--cached", "--name-only", "HEAD", "--")
    ):
        raise ValueError(f"Changed Git trial worktree: {root}")
    generated = set(_generated(trial))
    entries = {
        str(path): signature
        for path, signature in _inventory(root, admin).items()
        if path not in generated
    }
    size = sum(Path(name).stat().st_size for name in entries if not Path(name).is_dir())
    return entries, size


def _signature(path: Path) -> str:
    info = _directory(path) if stat.S_ISDIR(path.lstat().st_mode) else _file(path)
    return hashlib.sha256(repr(info).encode()).hexdigest()


def _inventory(*roots: Path) -> dict[Path, str]:
    entries = {}
    pending = [path for path in roots if _exists(path)]
    while pending:
        path = pending.pop()
        if path.resolve(strict=True) != path:
            raise ValueError(f"Redirected trial entry: {path}")
        entries[path] = _signature(path)
        if path.is_dir():
            pending.extend(path.iterdir())
    return entries


def _scope(trial: AttachedTrial) -> dict[str, object]:
    return {
        "schema": 1,
        "attachment": trial.scope(),
        "attempt": trial.job.attempt,
        "root": str(trial.models),
        "identity": list(trial.data_identity or ()),
        "parents": [
            list(_directory(parent))
            for parent in (trial.candidate.parent, trial.plan.source.registry, trial.record.parent)
        ],
    }


def _evidence(trial: AttachedTrial) -> dict[str, object]:
    trial.check_worktree(trial.files())
    generated = _generated(trial)
    untracked = {
        trial.candidate / name
        for name in _git(trial.candidate, "ls-files", "--others", "-z").decode().split("\0")
        if name
    }
    if untracked != set(generated) - {trial.candidate / manifest_path(trial.recipe.name)}:
        raise ValueError("Unexpected files in generated trial checkout")
    digest, size = _snapshot(trial)
    return {
        **_scope(trial),
        "checkout": digest,
        "generated": {str(path): list(_file(path)) for path in generated},
        "bytes": size + sum(path.stat().st_size for path in generated),
    }


def capture_trial_creation(trial: AttachedTrial, *, created: bool) -> dict[str, object] | None:
    """Never claim an existing checkout or turn missing ownership into a test failure."""
    if not trial.candidate_batch:
        return None
    try:
        evidence = _evidence(trial)
        if created:
            if _exists(_receipt(trial)):
                raise ValueError("Conflicting trial ownership receipt")
        elif _parse(read_bounded_record(_receipt(trial))) != {
            **evidence,
            "record": list(_file(trial.record)),
        }:
            raise ValueError("Trial no longer matches its creation receipt")
    except (OSError, ValueError, subprocess.SubprocessError) as error:
        print(f"Keep trial without confirmed ownership: {error}", file=sys.stderr)
        return None
    return evidence


def seal_trial_record(trial: AttachedTrial, evidence: dict[str, object] | None) -> None:
    if evidence is None:
        return
    try:
        receipt = {**evidence, "record": _file(trial.record)}
        raw = json.dumps(receipt, sort_keys=True).encode()
        if len(raw) > MAX_METADATA_BYTES:
            raise ValueError("Trial ownership inventory is too large")
        _write(_receipt(trial), raw)
    except (OSError, ValueError) as error:
        print(f"Cannot save trial ownership receipt; keep the trial: {error}", file=sys.stderr)


@dataclass(frozen=True)
class OwnedTrial:
    attachment: AttachedTrial
    receipt: bytes

    @property
    def paths(self) -> tuple[Path, ...]:
        trial = self.attachment
        return trial.candidate, _admin(trial), trial.record

    @property
    def _removal(self) -> Path:
        return _receipt(self.attachment).with_suffix(".removing")

    def _remaining(self) -> dict[Path, str]:
        # Git can stop halfway through either tree. Only compare paths still present;
        # never trust a path from the receipt as a deletion target.
        root, admin, _ = self.paths
        removal = _parse(read_bounded_record(self._removal))
        expected = _parse(self.receipt).get("checkout")
        if (
            not isinstance(expected, dict)
            or removal.get("receipt") != hashlib.sha256(self.receipt).hexdigest()
        ):
            raise ValueError("Trial removal intent differs from reviewed evidence")
        expected[str(root / manifest_path(self.attachment.recipe.name))] = removal.get("manifest")
        remaining = _inventory(root, admin)
        if any(expected.get(str(path)) != signature for path, signature in remaining.items()):
            raise ValueError("Unexpected or replaced entry in interrupted trial removal")
        return remaining

    def _finish_removal(self) -> None:
        remaining = self._remaining()
        for path, signature in reversed(remaining.items()):
            if path.resolve(strict=True) != path or _signature(path) != signature:
                raise ValueError(f"Trial entry changed during recovery: {path}")
            if path.is_dir():
                path.rmdir()
            else:
                path.unlink()

    def verify(self, *, replay: bool) -> int:
        trial = self.attachment
        root, admin, record = self.paths
        value = _parse(self.receipt)
        if any(value.get(key) != expected for key, expected in _scope(trial).items()):
            raise ValueError(f"Changed trial creation scope: {record}")
        if not _exists(record):
            if replay and not _exists(root) and not _exists(admin):
                return 0
            raise ValueError(f"Missing trial record: {record}")
        if value.get("record") != list(_file(record)):
            raise ValueError(f"Changed trial record: {record}")
        state = _parse(read_bounded_record(record))
        if state.get("image_id") != trial.job.image_id:
            raise ValueError(f"Wrong trial image: {record}")
        trial.check_state(state, trial.files())
        if replay and not _exists(root) and not _exists(admin):
            return record.stat().st_size
        if replay and _exists(self._removal):
            self._remaining()
            return record.stat().st_size
        digest, size = _snapshot(trial)
        if digest != value.get("checkout"):
            raise ValueError(f"Dirty or replaced candidate trial worktree: {root}")
        generated = value.get("generated")
        manifest = manifest_path(trial.recipe.name)
        for path in _generated(trial):
            if replay and path == root / manifest:
                if read_bounded_record(path) == _git(root, "show", f"HEAD:{manifest}"):
                    continue
            elif replay and not _exists(path):
                continue
            if not isinstance(generated, dict) or generated.get(str(path)) != list(_file(path)):
                raise ValueError(f"Changed generated trial file: {path}")
            size += path.stat().st_size
        return size + record.stat().st_size

    def remove_worktree(self) -> None:
        trial = self.attachment
        root, admin, _ = self.paths
        self.verify(replay=True)
        if _exists(self._removal):
            self._finish_removal()
            return
        if not _exists(root):
            return
        manifest = manifest_path(trial.recipe.name)
        original = _git(root, "show", f"HEAD:{manifest}")
        if read_bounded_record(root / manifest) != original:
            _write(root / manifest, original)
        for path in _generated(trial):
            if path != root / manifest:
                path.unlink(missing_ok=True)
        self.verify(replay=True)
        if _git(root, "status", "--porcelain", "--ignored", "--untracked-files=all", "-z"):
            raise ValueError(f"Dirty trial checkout: {root}")
        intent = {
            "receipt": hashlib.sha256(self.receipt).hexdigest(),
            "manifest": _signature(root / manifest),
        }
        _write(self._removal, json.dumps(intent).encode())
        _git(trial.plan.source.checkout, "worktree", "remove", "--", str(root))
        if _exists(root) or _exists(admin):
            raise ValueError(f"Git did not retire trial worktree: {root}")

    def remove_record(self) -> None:
        root, admin, record = self.paths
        if _exists(root) or _exists(admin):
            raise ValueError(f"Trial worktree still present: {root}")
        self.verify(replay=True)
        record.unlink(missing_ok=True)
        directory = os.open(record.parent, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
        try:
            os.fsync(directory)
        finally:
            os.close(directory)


@dataclass(frozen=True)
class TrialRetirement:
    trials: tuple[OwnedTrial, ...]
    proof: str
    size: int

    @property
    def paths(self) -> tuple[Path, ...]:
        return tuple(path for trial in self.trials for path in trial.paths)

    def reject_reference(self, reference: Path) -> None:
        if any(reference.resolve().is_relative_to(path) for path in self.paths):
            raise ValueError(f"Another managed operation refers to a candidate trial: {reference}")

    def check_mounts(self, prefix: Path, engine: DockerEngine, daemon: str) -> None:
        paths = tuple(path for path in self.paths if _exists(path))
        if not paths:
            return
        require_unmounted_paths(paths)
        if engine.identity() != daemon:
            raise ValueError("Candidate Docker daemon changed during trial retirement")
        bindings = inspect_recorded_bindings(paths, prefix=prefix, current=engine)
        if bindings:
            raise ValueError(f"Container mounts a trial path: {bindings[0].source}")
        require_unmounted_paths(paths)


def review_trials(
    scope: BuildScope,
    job: BuildJob,
    image_proof: str,
    batch: CandidateTestBatch | None,
    *,
    guards: ExitStack | None = None,
    replay: bool = False,
) -> TrialRetirement:
    if batch is None:
        return TrialRetirement((), image_proof, 0)
    review = batch.review
    if (
        not job.attempt
        or not job.image_id
        or batch.attempt != CandidateTestAttempt(job.identifier, job.attempt, job.image_id)
        or batch.pending
        or batch.stopped
        or batch.reconcile_required
        or any(item.status not in ("passed", "failed") for item in batch.outcomes)
    ):
        raise ValueError("Candidate-test history may still need this image")
    root = review.data_root
    require_data_root(root, review.data_root_identity)
    if guards is not None:
        if review.family == "comfyui":
            guards.enter_context(comfyui_data_guard(root, exclusive=True))
        guards.enter_context(
            data_guard(root, exclusive=True, expected_identity=review.data_root_identity)
        )
    elif conflicting_flock({root / ".lifecycle.lock": True, root / ".comfyui-data.lock": True}):
        raise ValueError("A candidate-test data writer is active")
    require_no_interrupted_jobs(scope.prefix, root)
    plan, current = read_successful_runtime_build(scope, job.identifier)
    if current != job or review_trial_installation(plan) != review.installation:
        raise ValueError("Candidate-test installation or attempt changed")
    journal = scope.job_directory(job.identifier) / CANDIDATE_TEST_JOURNAL
    digest = hashlib.sha256(image_proof.encode())
    digest.update(hashlib.sha256(read_bounded_record(journal)).digest())
    trials = []
    size = 0
    for outcome in batch.outcomes:
        name = outcome.recipe_id
        instance_name(name)
        recipes = discover_recipes(
            scope.prefix / "app/recipes", name=name, local=False, prefix=scope.prefix, bounded=True
        )
        if name not in recipes or recipes[name].runtime_source.name != plan.family:
            raise ValueError(f"Missing canonical trial recipe: {name}")
        attached = installed_trial_attachment(plan, job, recipes[name], root, review.installation)
        attached = replace(attached, data_identity=review.data_root_identity)
        for target in review.recipes:
            if (
                target.recipe_id == name
                and tuple(sorted(attached.config.items())) != target.config_sha256
            ):
                raise ValueError(f"Candidate-test configuration changed: {name}")
        try:
            receipt = read_bounded_record(_receipt(attached))
        except FileNotFoundError as error:
            raise ValueError(f"No durable trial creation receipt: {name}") from error
        owned = OwnedTrial(attached, receipt)
        size += owned.verify(replay=replay)
        trials.append(owned)
        digest.update(hashlib.sha256(receipt).digest())
    retirement = TrialRetirement(tuple(trials), digest.hexdigest(), size)
    retirement.reject_reference(root)
    selections = scope.prefix / "selections"
    if _exists(selections):
        for path in selections.iterdir():
            stack = read_selection(scope.prefix, path.stem)
            if stack is None:
                raise ValueError(f"Missing trial selection: {path}")
            retirement.reject_reference(Path(stack.models))
            for entry in stack.entries:
                retirement.reject_reference(Path(entry.trial))
            for pin in (stack.baseline, *(entry.pin for entry in stack.entries)):
                retirement.reject_reference(pin.directory(scope.prefix / "app"))
    for _, preparation in iter_jobs(scope.prefix):
        for location in preparation.selection.paths:
            retirement.reject_reference(Path(location))
    return retirement

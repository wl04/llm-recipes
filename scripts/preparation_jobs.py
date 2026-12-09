"""Durable preparation observations, not authority to resume or remove execution."""

import hashlib
import json
import os
import re
import stat
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid4

from launcher import LaunchOptions, Recipe, image_reference, instance_name, validate_options
from lifecycle_locks import file_guard

JOB_STATES = {"pending", "running", "completed", "failed", "cancelled", "needs-recovery"}
STAGE_STATES = JOB_STATES | {"awaiting-verification"}
MAX_RECORD_BYTES = 4 * 1024 * 1024


def _absolute(value: str) -> Path:
    if not isinstance(value, str) or not Path(value).is_absolute():
        raise ValueError("Preparation paths must be absolute")
    if os.path.normpath(value) != value:
        raise ValueError("Preparation paths must be normalized")
    return Path(value)


def _unredirected(path: Path) -> None:
    _absolute(str(path))
    if path != path.resolve():
        raise ValueError(f"Redirected preparation path: {path}")


def _timestamp() -> str:
    return datetime.now(UTC).isoformat()


@dataclass(frozen=True)
class ProcessIdentity:
    pid: int
    start_ticks: int
    boot_id: str

    def __post_init__(self) -> None:
        if type(self.pid) is not int or self.pid <= 0:
            raise ValueError("Invalid process PID")
        if type(self.start_ticks) is not int or self.start_ticks < 0:
            raise ValueError("Invalid process start ticks")
        if not isinstance(self.boot_id, str) or str(UUID(self.boot_id)) != self.boot_id:
            raise ValueError("Invalid process boot ID")


def identify_process(pid: int, *, proc: Path = Path("/proc")) -> ProcessIdentity | None:
    """Return absent only for a missing process; access and malformed evidence raise."""
    if type(pid) is not int or pid <= 0:
        raise ValueError("Invalid process PID")
    try:
        observed = (proc / str(pid) / "stat").read_text()
    except FileNotFoundError:
        return None
    prefix, separator, fields = observed.rpartition(")")
    if not separator or not prefix.startswith(f"{pid} ("):
        raise ValueError("Malformed process identity")
    values = fields.split()
    if len(values) < 20:
        raise ValueError("Incomplete process identity")
    boot = (proc / "sys/kernel/random/boot_id").read_text().strip()
    return ProcessIdentity(pid, int(values[19]), boot)


def is_process_current(identity: ProcessIdentity, *, proc: Path = Path("/proc")) -> bool:
    """Observe identity only; callers must close the PID-reuse race before signalling."""
    return identify_process(identity.pid, proc=proc) == identity


@dataclass(frozen=True)
class SourceInput:
    path: str
    sha256: str
    size: int

    def __post_init__(self) -> None:
        _absolute(self.path)
        if not isinstance(self.sha256, str) or not re.fullmatch(r"[0-9a-f]{64}", self.sha256):
            raise ValueError("Invalid input checksum")
        if type(self.size) is not int or self.size < 0:
            raise ValueError("Invalid input size")


def _snapshot(path: Path) -> SourceInput:
    _unredirected(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(descriptor, "rb") as stream:
        before = os.fstat(stream.fileno())
        if not stat.S_ISREG(before.st_mode):
            raise ValueError(f"Preparation input is not a regular file: {path}")
        checksum = hashlib.file_digest(stream, "sha256").hexdigest()
        after = os.fstat(stream.fileno())
    _unredirected(path)
    current = path.stat()
    identities = [
        (item.st_dev, item.st_ino, item.st_size, item.st_mtime_ns, item.st_ctime_ns)
        for item in (before, after, current)
    ]
    if identities[0] != identities[1] or identities[1] != identities[2]:
        raise ValueError(f"Preparation input changed while reading: {path}")
    return SourceInput(str(path), checksum, after.st_size)


@dataclass(frozen=True)
class PreparationSelection:
    recipe: str
    recipe_directory: str
    runtime: str
    runtime_directory: str
    runtime_source: str
    scripts_directory: str
    models: str
    adapter: str
    image: str
    context: int
    draft: str
    vision: str
    assets: tuple[str, ...]
    inputs: tuple[SourceInput, ...]

    def __post_init__(self) -> None:
        instance_name(self.recipe)
        for path in self.paths:
            _absolute(path)
        image_reference(self.image)
        if not isinstance(self.runtime, str) or not self.runtime:
            raise ValueError("Missing selected runtime")
        if type(self.context) is not int:
            raise ValueError("Invalid preparation context")
        validate_options(
            LaunchOptions(
                self.recipe,
                Path(self.models),
                Path(self.models),
                self.context,
                self.draft,
                self.vision,
                8000,
            ),
            self.adapter,
        )
        if not isinstance(self.assets, tuple) or any(not isinstance(a, str) for a in self.assets):
            raise ValueError("Invalid asset selection")
        for asset in self.assets:
            instance_name(asset.removeprefix("workflow:"))
        if not isinstance(self.inputs, tuple) or not self.inputs:
            raise ValueError("Preparation requires pinned source inputs")
        if any(not isinstance(item, SourceInput) for item in self.inputs):
            raise ValueError("Invalid source input")
        if len({item.path for item in self.inputs}) != len(self.inputs):
            raise ValueError("Duplicate source inputs")

    @property
    def paths(self) -> tuple[str, ...]:
        return (
            self.recipe_directory,
            self.runtime_directory,
            self.runtime_source,
            self.scripts_directory,
            self.models,
        )

    @property
    def fingerprint(self) -> str:
        encoded = json.dumps(asdict(self), sort_keys=True, separators=(",", ":")).encode()
        return hashlib.sha256(encoded).hexdigest()


def capture_selection(
    recipe: Recipe,
    models: Path,
    *,
    scripts: Path,
    inputs: tuple[Path, ...],
    assets: tuple[str, ...] = (),
) -> PreparationSelection:
    """Snapshot an already resolved selection and its explicit pinned input closure."""
    selection = PreparationSelection(
        recipe.name,
        str(recipe.directory),
        recipe.runtime,
        str(recipe.runtime_directory),
        str(recipe.runtime_source),
        str(scripts),
        str(models),
        recipe.adapter,
        recipe.image,
        recipe.context,
        recipe.draft,
        recipe.vision,
        assets,
        tuple(_snapshot(path) for path in sorted(inputs)),
    )
    for path in selection.paths:
        _unredirected(Path(path))
    return selection


def verify_selection(selection: PreparationSelection) -> None:
    for path in selection.paths:
        _unredirected(Path(path))
    if tuple(_snapshot(Path(item.path)) for item in selection.inputs) != selection.inputs:
        raise ValueError("Preparation source inputs changed")


@dataclass(frozen=True)
class StageRecord:
    name: str
    state: str = "pending"
    process: ProcessIdentity | None = None
    returncode: int | None = None
    verified: bool = False
    error: str | None = None
    container: str | None = None

    def __post_init__(self) -> None:
        instance_name(self.name)
        if self.container is not None:
            instance_name(self.container)
        if self.state not in STAGE_STATES or type(self.verified) is not bool:
            raise ValueError("Invalid preparation stage state")
        if self.process is not None and not isinstance(self.process, ProcessIdentity):
            raise ValueError("Invalid recorded process")
        if self.returncode is not None and type(self.returncode) is not int:
            raise ValueError("Invalid recorded exit status")
        if self.error is not None and not isinstance(self.error, str):
            raise ValueError("Invalid recorded failure")
        if self.returncode is not None and self.process is None:
            raise ValueError("Exit status without process identity")
        if self.verified != (self.state == "completed"):
            raise ValueError("Inconsistent artifact verification")
        if self.verified and self.returncode != 0:
            raise ValueError("Successful verification requires a zero exit status")
        if self.state == "pending" and (self.process is not None or self.returncode is not None):
            raise ValueError("Pending stage has execution evidence")
        if self.state == "awaiting-verification" and self.returncode is None:
            raise ValueError("Verification requires an exit status")


@dataclass(frozen=True)
class JobRecord:
    identifier: str
    selection: PreparationSelection
    fingerprint: str
    owner: ProcessIdentity
    stages: tuple[StageRecord, ...]
    created_at: str
    updated_at: str
    state: str = "pending"
    schema: int = 1

    def __post_init__(self) -> None:
        if not isinstance(self.identifier, str) or not re.fullmatch(
            r"[0-9a-f]{32}", self.identifier
        ):
            raise ValueError("Invalid preparation job ID")
        if type(self.schema) is not int or self.schema != 1 or self.state not in JOB_STATES:
            raise ValueError("Unsupported preparation record")
        if not isinstance(self.selection, PreparationSelection):
            raise ValueError("Invalid preparation selection")
        if self.fingerprint != self.selection.fingerprint:
            raise ValueError("Preparation selection fingerprint mismatch")
        if not isinstance(self.owner, ProcessIdentity):
            raise ValueError("Missing preparation owner identity")
        if not isinstance(self.stages, tuple) or not self.stages:
            raise ValueError("Preparation requires stages")
        if any(not isinstance(stage, StageRecord) for stage in self.stages):
            raise ValueError("Invalid preparation stages")
        if len({stage.name for stage in self.stages}) != len(self.stages):
            raise ValueError("Duplicate preparation stages")
        if (self.state == "completed") != all(stage.verified for stage in self.stages):
            raise ValueError("Inconsistent preparation completion")
        unfinished = False
        for stage in self.stages:
            if unfinished and stage.state != "pending":
                raise ValueError("Inconsistent preparation stage order")
            unfinished = unfinished or stage.state != "completed"
        states = {stage.state for stage in self.stages}
        expected = "running"
        if states == {"pending"}:
            expected = "pending"
        elif states == {"completed"}:
            expected = "completed"
        elif "failed" in states:
            expected = "failed"
        elif "cancelled" in states:
            expected = "cancelled"
        elif "needs-recovery" in states:
            expected = "needs-recovery"
        if self.state != expected:
            raise ValueError("Inconsistent preparation job state")
        for value in (self.created_at, self.updated_at):
            if not isinstance(value, str) or datetime.fromisoformat(value).tzinfo is None:
                raise ValueError("Invalid preparation timestamp")


@contextmanager
def _directory_fd(path: Path) -> Iterator[int]:
    _unredirected(path)
    descriptor = os.open(path, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        yield descriptor
    finally:
        os.close(descriptor)


def _ensure_directory(path: Path) -> None:
    _unredirected(path)
    if path.parent == path:
        return
    _ensure_directory(path.parent)
    try:
        path.mkdir(mode=0o700)
    except FileExistsError:
        if not path.is_dir():
            raise
    _unredirected(path)
    with _directory_fd(path.parent) as parent:
        os.fsync(parent)


def _write_record(directory: Path, record: JobRecord) -> None:
    content = json.dumps(asdict(record), sort_keys=True, indent=2).encode() + b"\n"
    if len(content) > MAX_RECORD_BYTES:
        raise ValueError("Preparation record is too large")
    _write_private(directory, "record.json", content)


def _write_private(directory: Path, name: str, content: bytes) -> None:
    with _directory_fd(directory) as parent:
        temporary = f".record-{uuid4().hex}"
        descriptor = os.open(
            temporary,
            os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
            0o600,
            dir_fd=parent,
        )
        try:
            with os.fdopen(descriptor, "wb") as stream:
                stream.write(content)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(temporary, name, src_dir_fd=parent, dst_dir_fd=parent)
            os.fsync(parent)
        finally:
            with suppress(FileNotFoundError):
                os.unlink(temporary, dir_fd=parent)


def record_worker_result(directory: Path, name: str, result: str) -> None:
    instance_name(name)
    _write_private(directory, f"{name}.exit", result.encode("ascii") + b"\n")


def read_worker_result(directory: Path, name: str) -> str:
    instance_name(name)
    with _directory_fd(directory) as parent:
        flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open(f"{name}.exit", flags, dir_fd=parent)
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Invalid preparation worker result")
            result = stream.read(32).decode("ascii").strip()
    if result not in {"not-started", "launch-failed"} and not re.fullmatch(r"-?[0-9]{1,3}", result):
        raise ValueError("Invalid preparation worker result")
    return result


def read_job(directory: Path) -> JobRecord:
    """Read immutable observations without creating directories or claiming liveness."""
    with _directory_fd(directory) as parent:
        descriptor = os.open(
            "record.json", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=parent
        )
        with os.fdopen(descriptor, "rb") as stream:
            if not stat.S_ISREG(os.fstat(stream.fileno()).st_mode):
                raise ValueError("Preparation record is not a regular file")
            content = stream.read(MAX_RECORD_BYTES + 1)
    if len(content) > MAX_RECORD_BYTES:
        raise ValueError("Preparation record is too large")
    try:
        raw = json.loads(content)
        selected = raw["selection"]
        selected["inputs"] = tuple(SourceInput(**item) for item in selected["inputs"])
        selected["assets"] = tuple(selected["assets"])
        raw["selection"] = PreparationSelection(**selected)
        raw["owner"] = ProcessIdentity(**raw["owner"])
        stages = []
        for item in raw["stages"]:
            if item["process"] is not None:
                item["process"] = ProcessIdentity(**item["process"])
            stages.append(StageRecord(**item))
        raw["stages"] = tuple(stages)
        record = JobRecord(**raw)
    except (KeyError, TypeError, ValueError) as error:
        raise ValueError(f"Invalid preparation record: {error}") from error
    if record.identifier != directory.name:
        raise ValueError("Preparation record identity differs from its directory")
    return record


class PreparationJournal:
    """Single-writer observations; an unlocked record never proves execution stopped."""

    def __init__(self, directory: Path, record: JobRecord) -> None:
        self._directory = directory
        self._record = record
        self._lock = threading.RLock()
        self._active = True
        self._poisoned = False

    @property
    def directory(self) -> Path:
        return self._directory

    @property
    def record(self) -> JobRecord:
        with self._lock:
            if self._poisoned:
                raise ValueError("Preparation journal durability is uncertain; reopen read-only")
            return self._record

    def log_path(self, name: str) -> Path:
        if not any(stage.name == name for stage in self.record.stages):
            raise ValueError("Unknown preparation stage")
        return self.directory / f"{name}.log"

    def _commit(self, record: JobRecord) -> None:
        if not self._active or self._poisoned:
            raise ValueError("Preparation journal writer is closed or uncertain")
        self._poisoned = True
        _write_record(self.directory, record)
        self._record = record
        self._poisoned = False

    def _stage(self, name: str) -> StageRecord:
        if self.record.state != "running":
            raise ValueError("Preparation job is not running")
        stage = next((stage for stage in self.record.stages if stage.name == name), None)
        if stage is None or stage.state not in {"running", "awaiting-verification"}:
            raise ValueError("Preparation stage is not active")
        return stage

    def _update(self, stage: StageRecord, *, state: str = "running") -> None:
        stages = tuple(stage if item.name == stage.name else item for item in self.record.stages)
        self._commit(replace(self.record, stages=stages, state=state, updated_at=_timestamp()))

    def begin_stage(self, name: str, *, container: str | None = None) -> None:
        with self._lock:
            if self.record.state not in {"pending", "running"}:
                raise ValueError("Preparation job cannot start another stage")
            stage = next((item for item in self.record.stages if not item.verified), None)
            if stage is None or stage.name != name or stage.state != "pending":
                raise ValueError("Preparation stages must execute once, in order")
            verify_selection(self.record.selection)
            self._update(replace(stage, state="running", container=container))

    def record_process(self, name: str, identity: ProcessIdentity) -> None:
        with self._lock:
            stage = self._stage(name)
            if stage.process is not None:
                raise ValueError("Preparation process identity is already recorded")
            self._update(replace(stage, process=identity))

    def record_exit(self, name: str, returncode: int) -> None:
        with self._lock:
            stage = self._stage(name)
            if stage.process is None or stage.returncode is not None:
                raise ValueError("Preparation exit requires a recorded, unfinished process")
            self._update(replace(stage, returncode=returncode, state="awaiting-verification"))

    def verify_stage(self, name: str, verify: Callable[[], None]) -> None:
        """Verifier must confirm artifacts AND termination of all owned execution."""
        with self._lock:
            stage = self._stage(name)
            if stage.returncode != 0:
                raise ValueError("Preparation verification requires a successful exit")
            try:
                verify_selection(self.record.selection)
                verify()
                verify_selection(self.record.selection)
            except Exception as error:  # External verification failures must retain uncertainty.
                self.fail_stage(name, str(error), execution_stopped=False)
                raise
            if self._stage(name) != stage:
                raise ValueError("Preparation stage changed during verification")
            finished = all(item.verified or item.name == name for item in self.record.stages)
            self._update(
                replace(stage, state="completed", verified=True),
                state="completed" if finished else "running",
            )

    def fail_stage(self, name: str, error: str, *, execution_stopped: bool = False) -> None:
        with self._lock:
            stage = self._stage(name)
            state = "failed" if execution_stopped else "needs-recovery"
            self._update(replace(stage, state=state, error=error), state=state)

    def finish_interrupted(self, *, execution_stopped: bool, cancelled: bool, detail: str) -> None:
        """Record the result of reconciliation performed under the operation's writer lease."""
        with self._lock:
            if self.record.state not in {"pending", "running", "needs-recovery"}:
                raise ValueError("Preparation job is not interrupted or active")
            stage = next(item for item in self.record.stages if not item.verified)
            state = "needs-recovery"
            if execution_stopped:
                state = "cancelled" if cancelled else "failed"
            self._update(replace(stage, state=state, error=detail), state=state)


def job_directory(prefix: Path, identifier: str) -> Path:
    if not re.fullmatch(r"[0-9a-f]{32}", identifier):
        raise ValueError("Invalid preparation job ID")
    return prefix / "operations/preparation" / identifier


@contextmanager
def open_job(prefix: Path, identifier: str) -> Iterator[PreparationJournal]:
    """Reopen only an existing record, excluding concurrent journal writers."""
    directory = job_directory(prefix, identifier)
    read_job(directory)
    with file_guard(prefix / "locks/operations" / f"{identifier}.lock", exclusive=True):
        journal = PreparationJournal(directory, read_job(directory))
        try:
            yield journal
        finally:
            with journal._lock:
                journal._active = False


def cancellation_requested(directory: Path) -> bool:
    try:
        mode = (directory / "cancel").lstat().st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISREG(mode):
        raise ValueError("Invalid preparation cancellation marker")
    return True


def request_cancel(directory: Path) -> None:
    """Ask the owned waiter to stop; never signal a PID from an on-disk record."""
    if read_job(directory).state not in {"pending", "running", "needs-recovery"}:
        return
    with _directory_fd(directory) as parent:
        flags = os.O_WRONLY | os.O_CREAT | os.O_NOFOLLOW | os.O_NONBLOCK
        descriptor = os.open("cancel", flags, 0o600, dir_fd=parent)
        try:
            if not stat.S_ISREG(os.fstat(descriptor).st_mode):
                raise ValueError("Invalid preparation cancellation marker")
            os.fsync(descriptor)
            os.fsync(parent)
        finally:
            os.close(descriptor)


@contextmanager
def create_job(
    prefix: Path,
    selection: PreparationSelection,
    stages: tuple[str, ...],
    *,
    identifier: str | None = None,
) -> Iterator[PreparationJournal]:
    """Persist intent under a writer lease; this lease is not artifact exclusion."""
    identifier = identifier if identifier is not None else uuid4().hex
    owner = identify_process(os.getpid())
    if owner is None:
        raise ValueError("Cannot identify the preparation owner")
    now = _timestamp()
    record = JobRecord(
        identifier,
        selection,
        selection.fingerprint,
        owner,
        tuple(StageRecord(name) for name in stages),
        now,
        now,
    )
    verify_selection(selection)
    locks = prefix / "locks/operations"
    _ensure_directory(locks)
    with file_guard(locks / f"{identifier}.lock", exclusive=True):
        operations = prefix / "operations/preparation"
        _ensure_directory(operations)
        directory = operations / identifier
        directory.mkdir(mode=0o700)
        with _directory_fd(operations) as parent:
            os.fsync(parent)
        _write_record(directory, record)
        journal = PreparationJournal(directory, record)
        try:
            yield journal
        finally:
            with journal._lock:
                journal._active = False

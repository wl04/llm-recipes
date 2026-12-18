"""Read models and client-facing service ports. Commands must recheck preconditions."""

from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import Protocol

from llm_recipes.domain.contracts import Options, Reason, Review, Scalar, digest


@dataclass(frozen=True, slots=True)
class StorageLocation:
    """The nearest existing directory identifies the filesystem before creation."""

    path: Path
    available: int
    filesystem: str | None
    ancestor: Path
    device: int
    inode: int


class Workspace(StrEnum):
    PROFILES = "profiles"
    MODELS = "models"
    RUNTIMES = "runtimes"
    INSTANCES = "instances"
    JOBS = "jobs"


@dataclass(frozen=True, slots=True)
class Row:
    key: str
    revision: str
    label: str
    state: str
    summary: str = ""
    details: Options = ()
    actions: tuple[str, ...] = ()
    releases: tuple[tuple[str, str], ...] = ()


@dataclass(frozen=True, slots=True)
class Snapshot:
    scope: Workspace
    store: str
    revision: str
    observed_at: float
    rows: tuple[Row, ...] = ()
    problem: Reason | None = None
    blockers: tuple[str, ...] = ()
    fresh: bool = True
    offline: bool = False


class StoreStatus(StrEnum):
    COMPATIBLE = "compatible"
    LEGACY_SCHEMA = "legacy-schema"
    NEWER_SCHEMA = "newer-schema"
    UNRELATED_DATABASE = "unrelated-database"
    UNSUPPORTED_SCHEMA = "unsupported-schema"
    UNSUPPORTED_WRITER = "unsupported-writer"
    MISSING = "missing"
    UNAVAILABLE = "unavailable"
    AUTHORITY_CONFLICT = "authority-conflict"
    INTERRUPTED = "interrupted"
    BUSY = "busy"


@dataclass(frozen=True, slots=True)
class StoreEvidence:
    status: StoreStatus
    schema: int | None
    min_schema: int
    max_schema: int


class DataOrigin(StrEnum):
    ARGUMENT = "--data"
    ENVIRONMENT = "LLM_RECIPES_DATA"
    SETTINGS = "settings.toml"
    DEFAULT = "platform default"
    SESSION = "this session"


class RegistrationStatus(StrEnum):
    REGISTERED = "registered"
    MISSING = "missing"
    MALFORMED = "malformed"
    INACCESSIBLE = "inaccessible"


@dataclass(frozen=True, slots=True)
class StoragePaths:
    effective_data: str | None
    data_origin: DataOrigin
    effective_database: str
    registration: RegistrationStatus
    registered_data: str | None = None
    registered_database: str | None = None


@dataclass(frozen=True, slots=True)
class Finding:
    subject: str
    severity: str
    detail: str
    observed_at: float
    reason: Reason | None = None
    expected: str = ""
    observed: str = ""
    remedy: str = ""
    fresh: bool = True
    storage: StoreEvidence | None = None
    storage_paths: StoragePaths | None = None


class StorageDecision(StrEnum):
    SAVE = "save"
    SESSION = "session"
    CONTINUE = "continue"


@dataclass(frozen=True, slots=True)
class StorageRecoveryReview:
    data: Path
    settings: Path
    proposed: Path | None
    revision: str
    decisions: tuple[StorageDecision, ...]


@dataclass(frozen=True, slots=True)
class StorageRecoveryReport:
    effective: Finding
    registered: Finding | None = None
    review: StorageRecoveryReview | None = None
    blocker: str = ""


@dataclass(frozen=True, slots=True)
class StorageHandoff:
    data: Path
    store: str
    registration: str
    session_only: bool


class StorageRecoveryPort(Protocol):
    def inspect(self, proposed: Path | None) -> StorageRecoveryReport: ...

    def resolve(
        self, review: StorageRecoveryReview, decision: StorageDecision
    ) -> StorageHandoff: ...

    def validate_handoff(self, handoff: StorageHandoff) -> None: ...


class JobState(StrEnum):
    QUEUED = "queued"
    RUNNING = "running"
    BLOCKED = "blocked"
    CANCELLING = "cancel_requested"
    UNCERTAIN = "needs_reconciliation"
    FAILED = "failed"
    CANCELLED = "cancelled"
    SUCCEEDED = "succeeded"

    @property
    def terminal(self) -> bool:
        return self in {self.FAILED, self.CANCELLED, self.SUCCEEDED}


class SubmissionState(StrEnum):
    ABSENT = "absent"
    UNKNOWN = "unknown"
    CONFIRMED = "confirmed"
    CLEARED = "history_cleared"


@dataclass(frozen=True, slots=True)
class Receipt:
    store: str
    submission_id: str
    digest: str
    job_id: str
    admitted_at: float
    disposition: str
    history_cleared: bool = False

    @property
    def state(self) -> SubmissionState:
        return SubmissionState.CLEARED if self.history_cleared else SubmissionState.CONFIRMED

    @property
    def detail_id(self) -> str | None:
        return None if self.history_cleared else self.job_id


@dataclass(frozen=True, slots=True)
class Progress:
    state: str
    detail: str = ""
    completed: int | None = None
    total: int | None = None
    outputs: Options = ()


@dataclass(frozen=True, slots=True)
class Job:
    id: str
    review: Review
    state: JobState
    revision: int
    progress: tuple[Progress, ...] = ()
    actions: tuple[str, ...] = ()
    attempt: int = 1
    started_at: float | None = None
    ended_at: float | None = None
    cancel_requested: bool = False


@dataclass(frozen=True, slots=True)
class GPU:
    host: str
    pci: str
    device: str
    unique_id: int
    gfx: str
    vram_bytes: int
    render: str
    groups: tuple[int, ...]

    @property
    def claim(self) -> str:
        return f"gpu:{self.host}:{self.pci}"


@dataclass(frozen=True, slots=True)
class Setting:
    key: str
    label: str
    kind: str
    default: Scalar
    description: str
    effects: tuple[str, ...]
    unit: str = ""
    minimum: int | None = None
    maximum: int | None = None
    choices: tuple[Scalar, ...] = ()
    requires: Options = ()
    advanced: bool = False
    multiple_of: int | None = None


@dataclass(frozen=True, slots=True)
class Request:
    operation: str
    target: str
    options: Options = ()
    offline: bool = False


@dataclass(frozen=True, slots=True)
class Allocation:
    device: str
    component: str
    bytes: int | None
    confidence: str
    source: str = ""
    upper_bytes: int | None = None
    fresh: bool = True
    shared_id: str = ""
    calibration: str = ""


@dataclass(frozen=True, slots=True)
class Estimate:
    allocations: tuple[Allocation, ...]
    peak_disk: int | None
    fit: str
    assumptions: tuple[str, ...] = ()
    recommendations: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class InstanceKey:
    endpoint: str
    daemon: str
    container: str

    @property
    def key(self) -> str:
        return digest((self.endpoint, self.daemon, self.container))


@dataclass(frozen=True, slots=True)
class Connection:
    instance: InstanceKey
    url: str
    served_id: str
    context: int
    output_limit: int | None
    capabilities: Options


@dataclass(frozen=True, slots=True)
class Report:
    provider: str
    version: str
    outcome: str
    metrics: Options
    artifacts: tuple[str, ...]
    warnings: tuple[str, ...] = ()


class Planning(Protocol):
    def describe_settings(self, adapter: str, release: str) -> tuple[Setting, ...]: ...
    def estimate_resources(self, request: Request, facts: Snapshot) -> Estimate: ...
    def resolve(self, request: Request, facts: Snapshot) -> Row: ...
    def compare(self, current: Request, proposed: Request, facts: Snapshot) -> Review: ...


class Instances(Protocol):
    def describe_connection(self, instance: InstanceKey) -> Connection: ...
    def logs(self, instance: InstanceKey, limit: int) -> tuple[str, ...]: ...


class Observations(Protocol):
    def observe(self, scope: Workspace, subject: str = "") -> Snapshot: ...
    def diagnose(self, scope: str, target: str = "") -> tuple[Finding, ...]: ...


class Lifecycle(Protocol):
    """Worker operations only, after admission and effect-intent recording."""

    def start(self, review: Review) -> InstanceKey: ...
    def stop(self, instance: InstanceKey) -> None: ...
    def verify(self, instance: InstanceKey, review: Review) -> tuple[Finding, ...]: ...
    def benchmark(self, instance: InstanceKey, review: Review) -> Report: ...


class Admissions(Protocol):
    def preview(self, request: Request, snapshot: Snapshot) -> Review: ...
    def approve(self, review: Review, submission_id: str) -> Receipt | Review: ...
    def inspect_submission(self, submission_id: str) -> Receipt | None:
        """Return None only for confirmed absence; raise Problem on failed reads."""
        ...


class Operations(Admissions, Protocol):
    def inspect_job(self, job_id: str) -> Job: ...
    def cancel(self, job_id: str, revision: int) -> Job: ...
    def resume(self, job_id: str, revision: int) -> Job: ...
    def reconcile(self, job_id: str, revision: int) -> Job: ...
    def retry_failed(self, job_id: str, revision: int) -> Review: ...

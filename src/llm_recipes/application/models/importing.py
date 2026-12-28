"""Review exact local model imports."""

import re
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from llm_recipes.application.contracts import Job, Progress, Request
from llm_recipes.application.models import SAFETENSORS_SIDECARS, ModelFile, Variant
from llm_recipes.application.models.local import selection_key
from llm_recipes.application.models.naming import CandidateName, Discovery
from llm_recipes.application.models.naming import display_name as validate_display_name
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import decode, document

IMPORT = "models.import"
TRANSFER = "transfer-import-file"
REGISTER = "register-import"
MODES = frozenset({"move", "copy", "symlink", "hard-link"})
type Stamp = tuple[int, int, int, int, int]
type Members = tuple[tuple[str, str], ...]


class DestinationOccupied(Problem):
    def __init__(self) -> None:
        super().__init__(Reason.CONFLICT, "Import destination already exists")


@dataclass(frozen=True, slots=True)
class ImportSource:
    target: Path
    stamp: Stamp
    link_stamp: Stamp | None = None


def import_request(
    paths: tuple[Path, ...],
    mode: str = "move",
    *,
    selected: str = "",
    name: str = "",
    offline: bool = False,
) -> Request:
    """Build the shared CLI and terminal request for an explicitly scoped input set."""
    if not paths:
        raise Problem(Reason.INVALID, "Select a model folder or files")
    sources = tuple(sorted(str(path.absolute()) for path in paths))
    return Request(
        IMPORT,
        sources[0],
        (("paths", canonical(sources)), ("mode", mode), ("variant", selected), ("name", name)),
        offline,
    )


def _json(raw: object) -> object:
    if not isinstance(raw, str):
        raise Problem(Reason.INVALID, "Missing local import evidence")
    return decode(raw.encode())


def _path(raw: object) -> Path:
    if not isinstance(raw, str) or not raw.isprintable():
        raise Problem(Reason.INVALID, "Expected an absolute local import path")
    path = Path(raw)
    if not path.is_absolute() or ".." in path.parts or path == Path("/") or str(path) != raw:
        raise Problem(Reason.INVALID, "Expected an absolute local import path")
    return path


def read_stamp(raw: object) -> Stamp:
    value = _json(raw)
    if not isinstance(value, list) or len(value) != 5:
        raise Problem(Reason.INVALID, "Invalid local import file identity")
    device, inode, size, modified, changed = value
    if not all(type(item) is int for item in (device, inode, size, modified, changed)):
        raise Problem(Reason.INVALID, "Invalid local import file identity")
    return device, inode, size, modified, changed


def read_import_members(pins: str) -> Members:
    descriptor = document(pins.encode())
    if descriptor.keys() != {"import", "members"} or descriptor["import"] != 1:
        raise Problem(Reason.INVALID, "Invalid model import record")
    return read_members(descriptor["members"])


def read_members(value: object) -> Members:
    if not isinstance(value, list) or not 0 < len(value) <= 4096:
        raise Problem(Reason.INVALID, "Invalid local import members")
    result = []
    seen = set()
    for item in value:
        if not isinstance(item, list) or len(item) != 2:
            raise Problem(Reason.INVALID, "Invalid local import member")
        name, target = item
        if not isinstance(name, str) or not _safe_name(name) or name in seen:
            raise Problem(Reason.INVALID, "Invalid local import filename")
        seen.add(name)
        result.append((name, str(_path(target)) if target else ""))
    return tuple(result)


def _safe_name(name: str) -> bool:
    return (
        name in SAFETENSORS_SIDECARS
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,249}\.gguf", name) is not None
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.+-]{0,239}\.safetensors", name) is not None
        or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,155}\.rad", name) is not None
        or name in {"mtp-inventory.json", "mtp-manifest.json"}
        or re.fullmatch(r"mtp\.[A-Za-z0-9_.-]{1,240}\.bin", name) is not None
    )


def _matches(file: ModelFile, identity: Stamp) -> bool:
    return (file.device, file.inode, file.size, file.changed_ns) == (
        identity[0],
        identity[1],
        identity[2],
        identity[4],
    )


def _transferred_source(
    directory: Path, file: ModelFile, step: Step, progress: Progress
) -> ImportSource:
    fields = dict(step.inputs)
    mode = fields.get("mode")
    if (
        step.kind != TRANSFER
        or step.target != str(directory / file.name)
        or fields.get("source") != file.path
        or mode not in {"copy", "symlink", "hard-link"}
        or progress.state != "succeeded"
    ):
        raise DestinationOccupied()
    expected = read_stamp(fields.get("stamp"))
    if mode == "hard-link":
        # Creating the link changes ctime on the original inode.
        published = read_stamp(dict(progress.outputs).get("stamp"))
        if published[:4] != expected[:4]:
            raise DestinationOccupied()
        expected = published
    if "blob" in fields or "link_stamp" in fields:
        return ImportSource(
            _path(fields.get("blob")), expected, read_stamp(fields.get("link_stamp"))
        )
    return ImportSource(Path(file.path), expected)


class Library(Protocol):
    def discover(self, paths: tuple[Path, ...]) -> Discovery: ...
    def preview(self, directory: Path, sources: tuple[Path, ...], mode: str, size: int) -> None: ...
    def available_bytes(self, directory: Path) -> int: ...
    def source(self, path: Path, mode: str) -> ImportSource: ...
    def move_file(self, step: Step, intent: str, *, recover: bool) -> Options: ...
    def observed(self, directory: Path, members: Members) -> Discovery: ...
    def check_receipts(self, directory: Path, job: Job, members: Members) -> None: ...
    def verify_remaining(self, job: Job) -> None: ...


@dataclass(frozen=True)
class Imports:
    store: str
    root: Path
    library: Library
    job: Callable[[], Job]
    register: Callable[[Step, str, Discovery, str, str], Options]
    recover_registration: Callable[[str], Options]
    validate_registration: Callable[[Path, Variant, CandidateName, str, str], None]
    successful_import: Callable[[str], Job | None]
    imported_label: Callable[[Job], str]

    def available_bytes(self, directory: Path) -> int:
        """Sample free space without making it part of the approval digest."""
        return self.library.available_bytes(directory)

    def _duplicate_model(
        self, directory: Path, variant: Variant, observed: tuple[ImportSource, ...]
    ) -> str:
        job = self.successful_import(str(directory))
        if job is None or len(job.review.steps) != len(variant.files) + 1:
            raise DestinationOccupied()
        pins = dict(job.review.steps[-1].inputs).get("pins")
        if not isinstance(pins, str):
            raise DestinationOccupied()
        for file, entry, step, progress in zip(
            variant.files, observed, job.review.steps[:-1], job.progress[:-1], strict=True
        ):
            expected = _transferred_source(directory, file, step, progress)
            if not _matches(file, entry.stamp) or entry != expected:
                raise Problem(Reason.CHANGED, "Model source changed since import")
        self.library.check_receipts(directory, job, read_import_members(pins))
        return self.imported_label(job)

    def plan(self, request: Request) -> Review:
        options = dict(request.options)
        raw = _json(options.get("paths"))
        mode, selected, name = (options.get(key) for key in ("mode", "variant", "name"))
        if (
            set(options) != {"paths", "mode", "variant", "name"}
            or len(request.options) != len(options)
            or not isinstance(raw, list)
            or not raw
            or len(raw) > 4096
            or not isinstance(mode, str)
            or mode not in MODES
            or not isinstance(selected, str)
            or not isinstance(name, str)
        ):
            raise Problem(Reason.INVALID, "Invalid local import options")
        sources = tuple(_path(value) for value in raw)
        if str(sources[0]) != request.target or len(set(sources)) != len(sources):
            raise Problem(Reason.INVALID, "Expected distinct local import paths")
        result = self.library.discover(sources)
        facts: Options = (("request", canonical(options)), ("mode", mode))
        keys = tuple(selection_key(variant) for variant in result.scan.variants)
        chosen = tuple(index for index, key in enumerate(keys) if not selected or key == selected)
        if len(chosen) != 1 or (result.scan.blockers and len(sources) > 1):
            blockers = result.scan.blockers or (
                "Selected variant changed" if selected else "Select one complete model variant",
            )
            choices = [
                [key, info.variant.name] for key, info in zip(keys, result.names, strict=True)
            ]
            return Review(
                self.store,
                IMPORT,
                request.target,
                (),
                (*facts, ("variants", canonical(choices))),
                offline=request.offline,
                blockers=blockers,
            )
        index = chosen[0]
        variant = result.scan.variants[index]
        if len(sources) > 1 and {file.path for file in variant.files} != set(map(str, sources)):
            raise Problem(Reason.INVALID, "Explicit files must form exactly one complete model")
        label = validate_display_name(name) if name else result.display_name((index,))
        paths = tuple(Path(file.path) for file in variant.files)
        first = re.sub(r"-[0-9]{5}-of-[0-9]{5}$", "", paths[0].stem)
        slug = re.sub(r"[^A-Za-z0-9_.-]+", "-", first).strip(".-")[:80] or "model"
        directory = self.root / f"{slug}-{digest(tuple(map(str, paths)))[:12]}"
        size = sum(file.size for file in variant.files) if mode == "copy" else 0
        facts = (*facts, ("destination", str(directory)), ("bytes_to_copy", size))
        try:
            observed = tuple(self.library.source(path, mode) for path in paths)
            try:
                self.library.preview(directory, paths, mode, size)
            except DestinationOccupied:
                duplicate = self._duplicate_model(directory, variant, observed)
                return Review(
                    self.store,
                    IMPORT,
                    request.target,
                    (),
                    (*facts, ("duplicate_model", duplicate)),
                    offline=request.offline,
                    blockers=(f"{duplicate} is already in Models.",),
                )
        except Problem as error:
            return Review(
                self.store,
                IMPORT,
                request.target,
                (),
                facts,
                offline=request.offline,
                blockers=(error.detail,),
            )
        claims = {f"import:{directory}"}
        transfers = []
        members = []
        for file, source, entry in zip(variant.files, paths, observed, strict=True):
            if not _safe_name(file.name) or source.name != file.name:
                raise Problem(Reason.INVALID, "Unsupported local import filename")
            identity = entry.stamp
            inputs: Options = (
                ("source", str(source)),
                ("mode", mode),
                ("stamp", canonical(identity)),
            )
            if entry.link_stamp is not None:
                inputs = (
                    *inputs,
                    ("blob", str(entry.target)),
                    ("link_stamp", canonical(entry.link_stamp)),
                )
            if not _matches(file, identity):
                raise Problem(Reason.CHANGED, "Model source changed after inspection")
            claims.add(f"file:{file.device}:{file.inode}")
            transfers.append(
                Step(
                    TRANSFER,
                    str(directory / file.name),
                    inputs,
                    size=file.size if mode == "copy" else 0,
                )
            )
            members.append((file.name, str(entry.target) if mode == "symlink" else ""))
        pins = canonical({"import": 1, "members": members})
        facts = (*facts, ("model", label))
        try:
            self.validate_registration(directory, variant, result.names[index], pins, label)
        except Problem as error:
            if error.reason != Reason.INVALID:
                raise
            return Review(
                self.store,
                IMPORT,
                request.target,
                (),
                facts,
                offline=request.offline,
                blockers=(error.detail,),
                warnings=result.scan.blockers,
            )
        registration = Step(REGISTER, str(directory), (("pins", pins), ("name", label)))
        return Review(
            self.store,
            IMPORT,
            request.target,
            (*transfers, registration),
            facts,
            tuple(sorted(claims)),
            request.offline,
            warnings=result.scan.blockers,
        )

    def execute(self, step: Step, intent: str, *, recover: bool = False) -> Options:
        if step.kind == TRANSFER:
            return self.library.move_file(step, intent, recover=recover)
        if step.kind != REGISTER:
            raise Problem(Reason.INVALID, "Invalid local import step")
        if recover:
            return self.recover_registration(intent)
        pins, name = (dict(step.inputs).get(key) for key in ("pins", "name"))
        descriptor = _json(pins)
        if not (isinstance(pins, str) and isinstance(name, str) and isinstance(descriptor, dict)):
            raise Problem(Reason.INVALID, "Invalid local import registration")
        directory = _path(step.target)
        members = read_members(descriptor.get("members"))
        self.library.check_receipts(directory, self.job(), members)
        observed = self.library.observed(directory, members)
        self.library.check_receipts(directory, self.job(), members)
        if observed.scan.blockers or len(observed.scan.variants) != 1:
            raise Problem(Reason.UNCERTAIN, "Imported model set is incomplete; inspect the job")
        return self.register(step, intent, observed, pins, name)

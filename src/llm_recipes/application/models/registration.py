"""Prepare exact model inputs and register only a complete, verified set."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID, uuid5

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.models import Scan
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import document


def _key(store: str, *values: str) -> str:
    return str(uuid5(UUID(store), canonical(values)))


def _records(store: str, scan: Scan, acquired: bool) -> tuple[Resource, ...]:
    artifacts: dict[str, Resource] = {}
    variants = []
    for variant in scan.variants:
        inputs = []
        for file in variant.files:
            key = _key(store, "file", file.path, file.sha256, str(file.device), str(file.inode))
            payload = asdict(file)
            payload.pop("name")
            payload["ownership"] = "verified-cache" if acquired else "external"
            artifacts[key] = Resource(key, Kind.ARTIFACT, Path(file.path).name, canonical(payload))
            inputs.append((file.name, key))
        material = asdict(variant)
        material.pop("files")
        key = _key(store, "variant", digest(asdict(variant)))
        variants.append(
            Resource(
                key, Kind.VARIANT, variant.files[0].name, canonical(material), tuple(sorted(inputs))
            )
        )
    proof = digest(asdict(scan))
    model = Resource(
        _key(store, "model", proof),
        Kind.MODEL,
        Path(scan.source).name,
        canonical({"source": scan.source, "proof": proof, "acquired": acquired}),
        tuple(sorted(("variant", variant.id) for variant in variants)),
    )
    return (*artifacts.values(), *variants, model)


def publish_missing(catalog: Resources, records: tuple[Resource, ...]) -> None:
    additions = []
    for record in records:
        try:
            saved = catalog.get(record.id)
        except Problem as exc:
            if exc.reason != Reason.MISSING:
                raise
            additions.append(record)
        else:
            if saved != record:
                raise Problem(Reason.CHANGED, "Resource identity changed", record.id)
    if additions:
        catalog.publish(tuple(additions))


@dataclass(frozen=True)
class Models:
    store: str
    catalog: Resources
    inspect: Callable[[Path], Scan]
    manifest: Callable[[Path], tuple[PinnedFile, ...]]
    available: Callable[[PinnedFile], bool]
    acquired: Callable[[Path, tuple[PinnedFile, ...]], Scan]
    download: Callable[[PinnedFile], Path]

    def preview(self, source: Path, offline: bool, *, acquire: bool) -> Review:
        if acquire:
            files = self.manifest(source)
            missing = [f for f in files if not self.available(f)]
            transfers = tuple(
                Step(
                    "download",
                    f.sha256,
                    (("file", canonical(asdict(f))),),
                    size=f.size,
                    access=("network",),
                    allow_reuse=True,
                )
                for f in missing
            )
            steps = (
                *transfers,
                Step(
                    "register-cache",
                    str(source),
                    (("files", canonical([asdict(f) for f in files])),),
                ),
            )
            return Review(
                self.store,
                "models.acquire",
                str(source),
                steps,
                claims=tuple(sorted({"blob:" + f.sha256 for f in files})),
                offline=offline,
                blockers=tuple(f"Offline: missing {f.name}" for f in missing if offline),
            )
        scan = self.inspect(source)
        observed = [f for variant in scan.variants for f in variant.files]
        files_json = canonical([asdict(f) for f in observed])
        step = Step(
            "register-external",
            str(source),
            (("proof", digest(asdict(scan))), ("files", files_json)),
            size=sum(f.size for f in observed),
            access=("read-only",),
        )
        claims = tuple(sorted({f"file:{f.device}:{f.inode}" for f in observed}))
        facts: Options = (
            ("variants", len(scan.variants)),
            ("duplicate_bytes", scan.duplicate_bytes),
            ("ownership", "external"),
        )
        return Review(
            self.store, "models.add", str(source), (step,), facts, claims, offline, scan.blockers
        )

    def scan(self, step: Step) -> Scan:
        source = Path(step.target)
        if step.kind == "register-external":
            scan = self.inspect(source)
            if digest(asdict(scan)) != dict(step.inputs)["proof"] or scan.blockers:
                raise Problem(Reason.CHANGED, "Local source changed")
            return scan
        files = self.manifest(source)
        if canonical([asdict(f) for f in files]) != dict(step.inputs)["files"] or not all(
            self.available(f) for f in files
        ):
            raise Problem(Reason.CHANGED, "Acquired files or source manifest changed")
        return self.acquired(source, files)

    def inspect_model(self, key: str) -> tuple[str, str]:
        record = self.catalog.get(key)
        if record.kind != Kind.MODEL:
            raise Problem(Reason.INVALID, "Expected a model")
        payload = document(record.payload.encode())
        source = Path(str(payload["source"]))
        if payload["acquired"]:
            scan = self.acquired(source, self.manifest(source))
        else:
            scan = self.inspect(source)
        return str(payload["proof"]), digest(asdict(scan))

    def perform(self, step: Step, *, observe_only: bool = False) -> Options:
        if step.kind == "download":
            from llm_recipes.application.models.sources import read_manifest

            raw = str(dict(step.inputs)["file"])
            (file,) = read_manifest(('{"schema":1,"files":[' + raw + "]}").encode())
            if file.sha256 != step.target:
                raise Problem(Reason.CHANGED, "Download identity changed")
            if observe_only:
                if not self.available(file):
                    raise Problem(Reason.MISSING, "Artifact not published")
            else:
                self.download(file)
            return (("sha256", file.sha256), ("size", file.size))
        if step.kind not in ("register-cache", "register-external"):
            raise Problem(Reason.UNSUPPORTED, "Unsupported model operation")
        records = _records(self.store, self.scan(step), step.kind == "register-cache")
        if observe_only:
            if any(self.catalog.get(record.id) != record for record in records):
                raise Problem(Reason.CHANGED, "Model registration changed")
        else:
            publish_missing(self.catalog, records)
        return (("model", records[-1].id),)

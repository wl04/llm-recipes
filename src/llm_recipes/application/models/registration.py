"""Prepare exact model inputs and register only a complete, verified set."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID, uuid5

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.models import ModelFile, Scan, Variant
from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import document


def _key(store: str, *values: str) -> str:
    return str(uuid5(UUID(store), canonical(values)))


def _artifact(store: str, file: ModelFile, intent: str | None = None) -> Resource:
    payload = asdict(file)
    payload.pop("name")
    payload.pop("ownership")
    key = _key(store, "file", digest(payload))
    receipt = canonical({**payload, "store": store, "intent": intent}) if intent else None
    return Resource(key, Kind.ARTIFACT, Path(file.path).name, canonical(payload), ownership=receipt)


def _records(store: str, scan: Scan, pins: str | None, catalog: Resources) -> tuple[Resource, ...]:
    artifacts: dict[str, Resource] = {}
    variants = []
    for variant in scan.variants:
        inputs = []
        for file in variant.files:
            artifact = _artifact(store, file)
            try:
                saved = catalog.get(artifact.id)
            except Problem as error:
                if error.reason != Reason.MISSING:
                    raise
            else:
                if saved.kind != Kind.ARTIFACT or saved.payload != artifact.payload:
                    raise Problem(Reason.CHANGED, "Artifact identity changed")
                artifact = saved
            artifacts[artifact.id] = artifact
            inputs.append((file.name, artifact.id))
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
        _key(store, "model", proof, pins or ""),
        Kind.MODEL,
        Path(scan.source).name,
        canonical({"source": scan.source, "proof": proof, "pins": pins}),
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
    publish_blob: Callable[[PinnedFile, str, bool], tuple[ModelFile, bool]]
    record_registration: Callable[[str, Step, str, str], None]
    registration: Callable[[str], tuple[str, str]]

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
            (
                "candidates",
                canonical(
                    [
                        {
                            "files": [f.name for f in variant.files],
                            "format": variant.format,
                            "architecture": variant.architecture,
                            "quantization": variant.quantization,
                        }
                        for variant in scan.variants
                    ]
                ),
            ),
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

    def inspect_model(self, key: str) -> tuple[str, Scan]:
        record = self.catalog.get(key)
        if record.kind != Kind.MODEL:
            raise Problem(Reason.INVALID, "Expected a model")
        payload = document(record.payload.encode())
        source = Path(str(payload["source"]))
        if isinstance(pins := payload["pins"], str):
            files = read_manifest(('{"schema":1,"files":' + pins + "}").encode())
            for file in files:
                if not self.available(file):
                    raise Problem(Reason.MISSING, "Acquired file missing", file.name)
            scan = self.acquired(source, files)
        else:
            scan = self.inspect(source)
        return str(payload["proof"]), scan

    def variant(self, key: str) -> Variant:
        if self.catalog.get(key).kind != Kind.VARIANT:
            raise Problem(Reason.INVALID, "Expected a model variant")
        parents = [r for r in self.catalog.consumers(key) if r.kind == Kind.MODEL]
        if not parents:
            raise Problem(Reason.MISSING, "No registered source for variant")
        for parent in parents:
            _, scan = self.inspect_model(parent.id)
            if scan.blockers:
                continue
            for candidate in scan.variants:
                if _key(self.store, "variant", digest(asdict(candidate))) == key:
                    return candidate
        raise Problem(Reason.CHANGED, "Selected model variant changed", key, "Review registration")

    def perform(self, step: Step, intent: str, *, recover: bool = False) -> Options:
        if step.kind == "download":
            raw = str(dict(step.inputs)["file"])
            (file,) = read_manifest(('{"schema":1,"files":[' + raw + "]}").encode())
            if file.sha256 != step.target:
                raise Problem(Reason.CHANGED, "Download identity changed")
            verified, created = self.publish_blob(file, intent, recover)
            artifact = _artifact(self.store, verified, intent if created else None)
            if created:
                publish_missing(self.catalog, (artifact,))
            return (
                ("sha256", file.sha256),
                ("size", file.size),
                ("artifact", artifact.id),
                ("device", verified.device),
                ("inode", verified.inode),
                ("reused", not created),
            )
        if step.kind not in ("register-cache", "register-external"):
            raise Problem(Reason.UNSUPPORTED, "Unsupported model operation")
        if recover:
            key, proof = self.registration(intent)
            model = self.catalog.get(key)
            if model.kind != Kind.MODEL or model.fingerprint != proof:
                raise Problem(Reason.CHANGED, "Model registration changed")
        else:
            pins = str(dict(step.inputs)["files"]) if step.kind == "register-cache" else None
            try:
                records = _records(self.store, self.scan(step), pins, self.catalog)
            except Problem as exc:
                raise Problem(Reason.FAILED, exc.detail, exc.resource, exc.remedy) from exc
            model = records[-1]
            self.record_registration(intent, step, model.id, model.fingerprint)
            publish_missing(self.catalog, records)
        return (("model", model.id), ("proof", model.fingerprint))

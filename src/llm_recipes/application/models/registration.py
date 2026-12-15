"""Prepare exact model inputs and register only a complete, verified set."""

from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID, uuid5

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.models import ModelFile, Scan, Variant
from llm_recipes.application.models.local import (
    SelectionChanged,
    copy_blockers,
    local_file,
    observed,
    read_copy,
    read_selection,
    select,
    selection,
)
from llm_recipes.application.models.local import (
    selection_key as selection_key,
)
from llm_recipes.application.models.pins import projector_record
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
        key = _key(store, "variant", selection_key(variant))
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


def _local_inputs(scan: Scan, keys: tuple[str, ...]) -> Options:
    inputs: Options = (
        ("proof", digest(asdict(scan))),
        ("files", canonical([asdict(f) for f in observed(scan)])),
    )
    return (*inputs, ("variants", canonical(keys))) if keys else inputs


def _pins(step: Step) -> str | None:
    inputs = dict(step.inputs)
    if step.kind == "register-cache":
        files = str(inputs["files"])
        if "proof" in inputs:
            return '{"local":' + files + "}"
        return files
    if "variants" in inputs:
        return canonical({"variants": inputs["variants"]})
    return None


def _copy_step(file: ModelFile) -> Step:
    return Step(
        "copy",
        file.sha256,
        (("file", canonical(asdict(file))),),
        size=file.size,
        access=("read-only", "managed storage"),
        allow_reuse=True,
    )


@dataclass(frozen=True)
class Models:
    store: str
    catalog: Resources
    inspect: Callable[[Path], Scan]
    manifest: Callable[[Path], tuple[PinnedFile, ...]]
    available: Callable[[PinnedFile | ModelFile], bool]
    acquired: Callable[[Path, tuple[PinnedFile | ModelFile, ...]], Scan]
    publish_blob: Callable[[PinnedFile, str, bool], tuple[ModelFile, bool]]
    record_registration: Callable[[str, Step, str, str], None]
    registration: Callable[[str], tuple[str, str]]
    partial_size: Callable[[PinnedFile], int]
    copy_blob: Callable[[ModelFile, str, bool], tuple[ModelFile, bool]] | None = None

    def pin_projector(self, source: Path, *, expected: tuple[PinnedFile, ...] | None = None) -> str:
        """Save metadata only. A profile must separately select and approve acquisition."""
        files = self.manifest(source)
        if expected is not None and files != expected:
            raise Problem(Reason.CHANGED, "Projector manifest changed; inspect again")
        record = projector_record(files)
        publish_missing(self.catalog, (record,))
        return record.id

    def preview(
        self,
        source: Path,
        offline: bool,
        *,
        acquire: bool,
        selected: tuple[str, ...] = (),
        copy: bool = False,
    ) -> Review:
        keys = selection(selected)
        if type(copy) is not bool or type(acquire) is not bool or (acquire and (keys or copy)):
            raise Problem(Reason.INVALID, "Selection and copy require a local source")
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
        discovery = self.inspect(source)
        scan = select(discovery, keys)
        local = observed(scan)
        inputs = _local_inputs(scan, keys)
        claims = {f"file:{f.device}:{f.inode}" for f in local}
        facts: Options = (
            ("variants", len(scan.variants)),
            ("duplicate_bytes", scan.duplicate_bytes),
            ("ownership", "managed storage" if copy else "external"),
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
        warnings: tuple[str, ...] = ()
        if keys:
            facts += (("request", canonical({"variants": canonical(keys)})),)
            excluded = len(discovery.variants) - len(scan.variants)
            warnings = discovery.blockers
            if excluded:
                warnings += (f"Excluded {excluded} unselected variants",)
        blockers = scan.blockers
        if copy:
            claims.update("blob:" + f.sha256 for f in local)
            facts += (
                ("source_ownership", "external, read-only"),
                ("reuse", "Reused blobs retain their existing ownership"),
            )
            blockers += copy_blockers(local)
            copies = (
                () if blockers else tuple(_copy_step(f) for f in local if not self.available(f))
            )
            steps = (*copies, Step("register-cache", str(source), inputs))
        else:
            steps = (
                Step(
                    "register-external",
                    str(source),
                    inputs,
                    size=sum(f.size for f in local),
                    access=("read-only",),
                ),
            )
        return Review(
            self.store,
            "models.copy" if copy else "models.add",
            str(source),
            steps,
            facts,
            tuple(sorted(claims)),
            offline,
            blockers,
            warnings,
        )

    def scan(self, step: Step) -> Scan:
        source = Path(step.target)
        inputs = dict(step.inputs)
        if step.kind == "register-external" or "proof" in inputs:
            keys = read_selection(inputs["variants"]) if "variants" in inputs else ()
            scan = select(self.inspect(source), keys)
            if scan.blockers or _local_inputs(scan, keys) != step.inputs:
                raise Problem(Reason.CHANGED, "Local source changed")
            if step.kind == "register-external":
                return scan
            local = observed(scan)
            if copy_blockers(local) or not all(self.available(f) for f in local):
                raise Problem(Reason.CHANGED, "Managed copy missing or ambiguous")
            return self.acquired(source, local)
        files = self.manifest(source)
        if canonical([asdict(f) for f in files]) != inputs["files"] or not all(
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
        proof = str(payload["proof"])
        pins = payload["pins"]
        if pins is None:
            return proof, self.inspect(source)
        if not isinstance(pins, str):
            raise Problem(Reason.INVALID, "Invalid model pins")
        files: tuple[PinnedFile | ModelFile, ...]
        if pins.startswith("{"):
            local = document(pins.encode())
            if local.keys() == {"variants"}:
                keys = read_selection(local["variants"])
                return proof, select(self.inspect(source), keys)
            if local.keys() != {"local"}:
                raise Problem(Reason.INVALID, "Invalid local model pins")
            files = read_copy(local["local"])
        else:
            files = read_manifest(('{"schema":1,"files":' + pins + "}").encode())
        for file in files:
            if not self.available(file):
                raise Problem(Reason.MISSING, "Acquired file missing", file.name)
        return proof, self.acquired(source, files)

    def variant(self, key: str) -> Variant:
        if self.catalog.get(key).kind != Kind.VARIANT:
            raise Problem(Reason.INVALID, "Expected a model variant")
        parents = [r for r in self.catalog.consumers(key) if r.kind == Kind.MODEL]
        if not parents:
            raise Problem(Reason.MISSING, "No registered source for variant")
        for parent in parents:
            try:
                _, scan = self.inspect_model(parent.id)
            except SelectionChanged:
                continue
            if scan.blockers:
                continue
            for candidate in scan.variants:
                if _key(self.store, "variant", selection_key(candidate)) == key:
                    return candidate
        raise Problem(Reason.CHANGED, "Selected model variant changed", key, "Review registration")

    def _transfer(self, step: Step, intent: str, recover: bool) -> Options:
        raw = str(dict(step.inputs).get("file"))
        if step.kind == "copy":
            local = local_file(document(raw.encode()))
            if step != _copy_step(local):
                raise Problem(Reason.CHANGED, "Copy identity changed")
            if self.copy_blob is None:
                raise Problem(Reason.UNSUPPORTED, "Local copy unavailable")
            verified, created = self.copy_blob(local, intent, recover)
            if (
                verified.sha256 != local.sha256
                or verified.size != local.size
                or (verified.device, verified.inode) == (local.device, local.inode)
            ):
                raise Problem(Reason.UNCERTAIN, "Managed copy identity changed")
        else:
            (file,) = read_manifest(('{"schema":1,"files":[' + raw + "]}").encode())
            if file.sha256 != step.target:
                raise Problem(Reason.CHANGED, "Download identity changed")
            verified, created = self.publish_blob(file, intent, recover)
        artifact = _artifact(self.store, verified, intent if created else None)
        if created:
            publish_missing(self.catalog, (artifact,))
        return (
            ("sha256", verified.sha256),
            ("size", verified.size),
            ("artifact", artifact.id),
            ("device", verified.device),
            ("inode", verified.inode),
            ("reused", not created),
        )

    def perform(self, step: Step, intent: str, *, recover: bool = False) -> Options:
        if step.kind in ("download", "copy"):
            return self._transfer(step, intent, recover)
        if step.kind not in ("register-cache", "register-external"):
            raise Problem(Reason.UNSUPPORTED, "Unsupported model operation")
        if recover:
            key, proof = self.registration(intent)
            model = self.catalog.get(key)
            if model.kind != Kind.MODEL or model.fingerprint != proof:
                raise Problem(Reason.CHANGED, "Model registration changed")
        else:
            try:
                records = _records(self.store, self.scan(step), _pins(step), self.catalog)
            except Problem as exc:
                raise Problem(Reason.FAILED, exc.detail, exc.resource, exc.remedy) from exc
            model = records[-1]
            self.record_registration(intent, step, model.id, model.fingerprint)
            publish_missing(self.catalog, records)
        return (("model", model.id), ("proof", model.fingerprint))

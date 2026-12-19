"""Prepare exact model inputs and register only a complete, verified set."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid5

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.models import ModelFile, Scan, Variant
from llm_recipes.application.models.importing import Members, read_import_members
from llm_recipes.application.models.local import selection_key
from llm_recipes.application.models.naming import (
    CandidateName,
    Discovery,
    Reported,
    VariantName,
    candidate_name,
)
from llm_recipes.application.models.naming import display_name as validate_display_name
from llm_recipes.application.models.pins import projector_record
from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import document

_NAME_CONFLICT = "Model already registered under a different display name. Use Rename in Models."
type VariantFiles = tuple[tuple[str, str], ...]


def _key(store: str, *values: str) -> str:
    return str(uuid5(UUID(store), canonical(values)))


def _artifact(store: str, file: ModelFile, intent: str | None = None) -> Resource:
    payload = asdict(file)
    payload.pop("name")
    payload.pop("ownership")
    key = _key(store, "file", digest(payload))
    receipt = canonical({**payload, "store": store, "intent": intent}) if intent else None
    return Resource(key, Kind.ARTIFACT, Path(file.path).name, canonical(payload), ownership=receipt)


def _variant_files(variant: Variant) -> VariantFiles:
    return tuple(sorted((file.name, file.sha256) for file in variant.files))


def _existing(catalog: Resources, key: str) -> Resource | None:
    try:
        return catalog.get(key)
    except Problem as error:
        if error.reason != Reason.MISSING:
            raise
    return None


def _records(
    store: str,
    scan: Scan,
    pins: str,
    catalog: Resources | None,
    name: str | None,
    names: dict[VariantFiles, VariantName],
) -> tuple[Resource, ...]:
    artifacts: dict[str, Resource] = {}
    variants = []
    presentation: dict[str, VariantName] = {}
    for variant in scan.variants:
        inputs = []
        for file in variant.files:
            artifact = _artifact(store, file)
            if catalog is not None and (saved := _existing(catalog, artifact.id)) is not None:
                if saved.kind != Kind.ARTIFACT or saved.payload != artifact.payload:
                    raise Problem(Reason.CHANGED, "Artifact identity changed")
                artifact = saved
            artifacts[artifact.id] = artifact
            inputs.append((file.name, artifact.id))
        material = asdict(variant)
        material.pop("files")
        key = _key(store, "variant", selection_key(variant))
        if name is not None:
            description = names.get(_variant_files(variant))
            if description is None:
                raise Problem(Reason.CHANGED, "Could not match a registered variant to its source")
            presentation[key] = description
        variants.append(
            Resource(
                key, Kind.VARIANT, variant.files[0].name, canonical(material), tuple(sorted(inputs))
            )
        )
    proof = digest(asdict(scan))
    payload = {"source": scan.source, "proof": proof, "pins": pins}
    model = Resource(
        _key(store, "model", proof, pins),
        Kind.MODEL,
        name if name is not None else Path(scan.source).name,
        canonical(
            {**payload, "presentation": {k: asdict(v) for k, v in presentation.items()}}
            if presentation
            else payload
        ),
        tuple(sorted(("variant", variant.id) for variant in variants)),
    )
    if catalog is not None and (saved := _existing(catalog, model.id)) is not None:
        if (
            saved.kind != Kind.MODEL
            or saved.inputs != model.inputs
            or saved.ownership != model.ownership
        ):
            raise Problem(Reason.CHANGED, "Model identity changed", model.id)
        saved_payload = document(saved.payload.encode())
        saved_payload.pop("presentation", None)
        if saved_payload != payload:
            raise Problem(Reason.CHANGED, "Model source changed", model.id)
        if name is not None and saved.label != name:
            raise Problem(Reason.CONFLICT, _NAME_CONFLICT, model.id)
        model = saved
    return (*artifacts.values(), *variants, model)


def _registration_proof(model: Resource) -> str:
    # Registration receipts bind the immutable graph, not subsequent catalog renames.
    source = document(model.payload.encode()).get("source")
    if not isinstance(source, str) or not Path(source).is_absolute():
        raise Problem(Reason.CHANGED, "Invalid model registration source", model.id)
    return replace(model, label=Path(source).name, revision=1).fingerprint


def publish_missing(
    catalog: Resources, records: tuple[Resource, ...], *, model_name: str | None = None
) -> None:
    additions = []
    for record in records:
        saved = _existing(catalog, record.id)
        if saved is None:
            additions.append(record)
        elif saved.kind == record.kind == Kind.MODEL:
            if model_name is not None and saved.label != model_name:
                raise Problem(Reason.CONFLICT, _NAME_CONFLICT, record.id)
            if replace(saved, label=record.label, revision=record.revision) != record:
                raise Problem(Reason.CHANGED, "Model identity changed", record.id)
        elif saved != record:
            raise Problem(Reason.CHANGED, "Resource identity changed", record.id)
    if additions:
        catalog.publish(tuple(additions))


class ModelCatalog(Resources, Protocol):
    def rename_model(self, key: str, name: str, *, expected: str) -> None: ...


@dataclass(frozen=True)
class Models:
    store: str
    catalog: ModelCatalog
    manifest: Callable[[Path], tuple[PinnedFile, ...]]
    available: Callable[[PinnedFile], bool]
    acquired: Callable[[Path, tuple[PinnedFile, ...]], Scan]
    publish_blob: Callable[[PinnedFile, str, bool], tuple[ModelFile, bool]]
    record_registration: Callable[[str, Step, str, str], None]
    registration: Callable[[str], tuple[str, str]]
    partial_size: Callable[[PinnedFile], int]
    discover_import: Callable[[tuple[Path, ...]], Discovery]
    read_import: Callable[[Path, Members], Discovery]

    def pin_projector(self, source: Path, *, expected: tuple[PinnedFile, ...] | None = None) -> str:
        """Save metadata only. A profile must separately select and approve acquisition."""
        files = self.manifest(source)
        if expected is not None and files != expected:
            raise Problem(Reason.CHANGED, "Projector manifest changed; inspect again")
        record = projector_record(files)
        publish_missing(self.catalog, (record,))
        return record.id

    def preview_acquire(self, source: Path, offline: bool) -> Review:
        files = self.manifest(source)
        missing = [file for file in files if not self.available(file)]
        transfers = tuple(
            Step(
                "download",
                file.sha256,
                (("file", canonical(asdict(file))),),
                size=file.size,
                access=("network",),
                allow_reuse=True,
            )
            for file in missing
        )
        register = Step(
            "register-cache", str(source), (("files", canonical([asdict(f) for f in files])),)
        )
        return Review(
            self.store,
            "models.acquire",
            str(source),
            (*transfers, register),
            claims=tuple(sorted({"blob:" + file.sha256 for file in files})),
            offline=offline,
            blockers=tuple(f"Offline: missing {file.name}" for file in missing if offline),
        )

    def rename(self, key: str, name: str, *, expected: str) -> None:
        """Rename a catalog model without accessing its model files."""
        self.catalog.rename_model(key, validate_display_name(name), expected=expected)

    def inspect_model(self, key: str) -> tuple[str, Scan]:
        record = self.catalog.get(key)
        if record.kind != Kind.MODEL:
            raise Problem(Reason.INVALID, "Expected a model")
        payload = document(record.payload.encode())
        source = Path(str(payload["source"]))
        proof = str(payload["proof"])
        pins = payload["pins"]
        if not isinstance(pins, str):
            raise Problem(Reason.INVALID, "Invalid model pins")
        if pins.startswith("{"):
            return proof, self.read_import(source, read_import_members(pins)).scan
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
        failure: Problem | None = None
        for parent in parents:
            try:
                _, scan = self.inspect_model(parent.id)
            except Problem as error:
                if failure is None:
                    failure = error
                continue
            if scan.blockers:
                continue
            for candidate in scan.variants:
                if _key(self.store, "variant", selection_key(candidate)) == key:
                    return candidate
        if failure is not None:
            raise failure
        raise Problem(Reason.CHANGED, "Selected model variant changed", key, "Review registration")

    def _transfer(self, step: Step, intent: str, recover: bool) -> Options:
        raw = str(dict(step.inputs).get("file"))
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

    def validate_import_registration(
        self, directory: Path, variant: Variant, candidate: CandidateName, pins: str, name: str
    ) -> None:
        """Validate the planned catalog records without publishing or inspecting the destination."""
        try:
            members = dict(read_import_members(pins))
            planned = replace(
                variant,
                files=tuple(
                    replace(file, path=members[file.name] or str(directory / file.name))
                    for file in variant.files
                ),
            )
            reported = Reported(candidate.title, candidate.variant.preparer)
            presentation = candidate_name(directory, planned, reported)
            _records(
                self.store,
                Scan(str(directory), (planned,), 0, ()),
                pins,
                None,
                name,
                {_variant_files(planned): presentation.variant},
            )
        except Problem as error:
            if error.reason != Reason.INVALID:
                raise
            raise Problem(
                Reason.INVALID,
                "Model metadata or paths cannot be represented in the model catalog. "
                "Select a different model or variant.",
            ) from error

    def register_import(
        self, step: Step, intent: str, discovery: Discovery, pins: str, name: str
    ) -> Options:
        """Publish the observed local variant after all import effects are verified."""
        names = {
            _variant_files(variant): entry.variant
            for variant, entry in zip(discovery.scan.variants, discovery.names, strict=True)
        }
        records = _records(self.store, discovery.scan, pins, self.catalog, name, names)
        return self._publish_registration(step, intent, records, name)

    def _publish_registration(
        self, step: Step, intent: str, records: tuple[Resource, ...], name: str | None
    ) -> Options:
        model = records[-1]
        proof = _registration_proof(model)
        self.record_registration(intent, step, model.id, proof)
        publish_missing(self.catalog, records, model_name=name)
        return (("model", model.id), ("proof", proof))

    def registered_model(self, key: str, proof: str) -> Resource:
        """Resolve the exact model recorded by a registration step."""
        model = self.catalog.get(key)
        if model.kind != Kind.MODEL or _registration_proof(model) != proof:
            raise Problem(Reason.CHANGED, "Model registration changed", key)
        return model

    def recover_registration(self, intent: str) -> Options:
        """Match recorded registration evidence without publishing new resources."""
        expected = intent
        try:
            key, proof = self.registration(intent)
            expected = key
            self.registered_model(key, proof)
        except Problem as error:
            # A missing store or authority is not evidence that this effect is absent.
            if error.reason == Reason.MISSING and error.resource != expected:
                raise Problem(Reason.UNAVAILABLE, error.detail, remedy=error.remedy) from error
            raise
        return (("model", key), ("proof", proof))

    def perform(self, step: Step, intent: str, *, recover: bool = False) -> Options:
        if step.kind == "download":
            return self._transfer(step, intent, recover)
        if step.kind != "register-cache":
            raise Problem(Reason.UNSUPPORTED, "Unsupported model operation")
        if recover:
            return self.recover_registration(intent)
        try:
            source = Path(step.target)
            files = self.manifest(source)
            pins = canonical([asdict(file) for file in files])
            if step.inputs != (("files", pins),) or not all(self.available(file) for file in files):
                raise Problem(Reason.CHANGED, "Acquired files or source manifest changed")
            scan = self.acquired(source, files)
            records = _records(self.store, scan, pins, self.catalog, None, {})
        except Problem as exc:
            raise Problem(Reason.FAILED, exc.detail, exc.resource, exc.remedy) from exc
        return self._publish_registration(step, intent, records, None)

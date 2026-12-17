"""Prepare exact model inputs and register only a complete, verified set."""

from collections.abc import Callable
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from typing import Protocol
from uuid import UUID, uuid5

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.models import ModelFile, Scan, Variant
from llm_recipes.application.models.importing import Members, read_members
from llm_recipes.application.models.local import (
    NON_GGUF,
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
from llm_recipes.application.models.naming import Discovery, VariantName
from llm_recipes.application.models.naming import display_name as validate_display_name
from llm_recipes.application.models.pins import projector_record
from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import document

_NAME_CONFLICT = "Model already registered under a different display name. Use Rename in Models."
type VariantFiles = tuple[tuple[str, str], ...]


def _no_import(_paths: tuple[Path, ...]) -> Discovery:
    raise Problem(Reason.UNSUPPORTED, "Local GGUF import is unavailable")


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
    pins: str | None,
    catalog: Resources,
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
            if (saved := _existing(catalog, artifact.id)) is not None:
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
        _key(store, "model", proof, pins or ""),
        Kind.MODEL,
        name if name is not None else Path(scan.source).name,
        canonical(
            {**payload, "presentation": {k: asdict(v) for k, v in presentation.items()}}
            if presentation
            else payload
        ),
        tuple(sorted(("variant", variant.id) for variant in variants)),
    )
    if (saved := _existing(catalog, model.id)) is not None:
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
    source = Path(str(document(model.payload.encode())["source"]))
    return replace(model, label=source.name, revision=1).fingerprint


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


class ModelCatalog(Resources, Protocol):
    def rename_model(self, key: str, name: str, *, expected: str) -> None: ...


@dataclass(frozen=True)
class Models:
    store: str
    catalog: ModelCatalog
    inspect: Callable[[Path], Scan]
    manifest: Callable[[Path], tuple[PinnedFile, ...]]
    available: Callable[[PinnedFile | ModelFile], bool]
    acquired: Callable[[Path, tuple[PinnedFile | ModelFile, ...]], Scan]
    publish_blob: Callable[[PinnedFile, str, bool], tuple[ModelFile, bool]]
    record_registration: Callable[[str, Step, str, str], None]
    registration: Callable[[str], tuple[str, str]]
    partial_size: Callable[[PinnedFile], int]
    discover: Callable[[Path], Discovery]
    discover_non_gguf: Callable[[Path], Discovery]
    copy_blob: Callable[[ModelFile, str, bool], tuple[ModelFile, bool]] | None = None
    discover_import: Callable[[tuple[Path, ...]], Discovery] = _no_import
    read_import: Callable[[Path, Members], Discovery] | None = None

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
        display_name: str | None = None,
        allow_legacy_gguf: bool = True,
    ) -> Review:
        keys = selection(selected)
        if (
            type(copy) is not bool
            or type(acquire) is not bool
            or (acquire and (keys or copy or display_name is not None))
        ):
            raise Problem(Reason.INVALID, "Selection, copy and display name require a local source")
        name = validate_display_name(display_name) if display_name is not None else None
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
        discovery = (
            self.inspect(source) if allow_legacy_gguf else self.discover_non_gguf(source).scan
        )
        pinned = keys
        if not allow_legacy_gguf and not copy and not keys and not discovery.blockers:
            # Keep external references independent of excluded GGUF files.
            pinned = selection(tuple(selection_key(variant) for variant in discovery.variants))
        scan = select(discovery, pinned)
        local = observed(scan)
        inputs = _local_inputs(scan, pinned)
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
        if not allow_legacy_gguf:
            facts += ((NON_GGUF, True),)
        request: Options = (("variants", canonical(keys)),) if keys else ()
        warnings: tuple[str, ...] = ()
        if name is not None:
            inputs += (("display_name", name),)
            request += (("display_name", name),)
            facts += (("display_name", name),)
        if not allow_legacy_gguf:
            inputs += ((NON_GGUF, True),)
        if request:
            facts += (("request", canonical(dict(request))),)
        if keys:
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
        if name is not None and not blockers and len(steps) == 1:
            final_scan = self.acquired(source, local) if copy else scan
            key = _key(self.store, "model", digest(asdict(final_scan)), _pins(steps[-1]) or "")
            saved = _existing(self.catalog, key)
            if saved is not None and saved.kind == Kind.MODEL and saved.label != name:
                blockers = (_NAME_CONFLICT,)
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

    def _registration_scan(
        self, step: Step, name: str | None
    ) -> tuple[Scan, dict[VariantFiles, VariantName]]:
        source = Path(step.target)
        inputs = dict(step.inputs)
        if step.kind == "register-external" or "proof" in inputs:
            keys = read_selection(inputs["variants"]) if "variants" in inputs else ()
            non_gguf = inputs.get(NON_GGUF) is True
            discover = self.discover_non_gguf if non_gguf else self.discover
            if name is not None:
                discovery = discover(source)
                scan = select(discovery.scan, keys)
                names = {
                    _variant_files(variant): entry.variant
                    for variant, entry in zip(discovery.scan.variants, discovery.names, strict=True)
                }
            else:
                scan = select(discover(source).scan if non_gguf else self.inspect(source), keys)
                names = {}
            expected = _local_inputs(scan, keys)
            if name is not None:
                expected += (("display_name", name),)
            if non_gguf:
                expected += ((NON_GGUF, True),)
            if scan.blockers or expected != step.inputs:
                raise Problem(Reason.CHANGED, "Local source changed")
            if step.kind == "register-external":
                return scan, names
            local = observed(scan)
            if copy_blockers(local) or not all(self.available(f) for f in local):
                raise Problem(Reason.CHANGED, "Managed copy missing or ambiguous")
            return self.acquired(source, local), names
        files = self.manifest(source)
        if (
            name is not None
            or canonical([asdict(f) for f in files]) != inputs["files"]
            or not all(self.available(f) for f in files)
        ):
            raise Problem(Reason.CHANGED, "Acquired files or source manifest changed")
        return self.acquired(source, files), {}

    def rename(self, key: str, name: str, *, expected: str) -> None:
        """Rename a catalog model without accessing its model files."""
        self.catalog.rename_model(key, validate_display_name(name), expected=expected)

    def _inspect_registered_local(self, record: Resource, source: Path) -> Scan:
        if all(
            document(self.catalog.get(key).payload.encode()).get("format") not in (None, "gguf")
            for _, key in record.inputs
        ):
            return self.discover_non_gguf(source).scan
        return self.inspect(source)

    def inspect_model(self, key: str) -> tuple[str, Scan]:
        record = self.catalog.get(key)
        if record.kind != Kind.MODEL:
            raise Problem(Reason.INVALID, "Expected a model")
        payload = document(record.payload.encode())
        source = Path(str(payload["source"]))
        proof = str(payload["proof"])
        pins = payload["pins"]
        if pins is None:
            return proof, self._inspect_registered_local(record, source)
        if not isinstance(pins, str):
            raise Problem(Reason.INVALID, "Invalid model pins")
        files: tuple[PinnedFile | ModelFile, ...]
        if pins.startswith("{"):
            local = document(pins.encode())
            if local.keys() == {"import", "members"} and local["import"] == 1:
                if self.read_import is None:
                    raise Problem(Reason.UNSUPPORTED, "Local GGUF import is unavailable")
                return proof, self.read_import(source, read_members(local["members"])).scan
            if local.keys() == {"variants"}:
                keys = read_selection(local["variants"])
                return proof, select(self._inspect_registered_local(record, source), keys)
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
        failure: Problem | None = None
        for parent in parents:
            try:
                _, scan = self.inspect_model(parent.id)
            except SelectionChanged:
                continue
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

    def recover_registration(self, intent: str) -> Options:
        """Match recorded registration evidence without publishing new resources."""
        key, proof = self.registration(intent)
        model = self.catalog.get(key)
        if model.kind != Kind.MODEL or _registration_proof(model) != proof:
            raise Problem(Reason.CHANGED, "Model registration changed")
        return (("model", key), ("proof", proof))

    def perform(self, step: Step, intent: str, *, recover: bool = False) -> Options:
        if step.kind in ("download", "copy"):
            return self._transfer(step, intent, recover)
        if step.kind not in ("register-cache", "register-external"):
            raise Problem(Reason.UNSUPPORTED, "Unsupported model operation")
        if recover:
            return self.recover_registration(intent)
        try:
            raw_name = dict(step.inputs).get("display_name")
            name = validate_display_name(raw_name) if raw_name is not None else None
            scan, names = self._registration_scan(step, name)
            records = _records(self.store, scan, _pins(step), self.catalog, name, names)
        except Problem as exc:
            raise Problem(Reason.FAILED, exc.detail, exc.resource, exc.remedy) from exc
        return self._publish_registration(step, intent, records, name)

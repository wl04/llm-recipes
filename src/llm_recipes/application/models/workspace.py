"""Read registered model metadata independently of optional source verification."""

from dataclasses import asdict, dataclass, replace

from llm_recipes.application.catalog import Kind, Resource, Resources
from llm_recipes.application.contracts import Job, JobState
from llm_recipes.application.models import ModelFile
from llm_recipes.application.models.importing import IMPORT, REGISTER, Members, read_import_members
from llm_recipes.application.models.local import local_file
from llm_recipes.application.models.naming import registered_variant_name
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Problem, Reason, digest
from llm_recipes.domain.json_input import document


@dataclass(frozen=True)
class RegisteredVariant:
    record: Resource
    name: str
    preparer: str | None
    format: str
    architecture: str | None
    quantization: tuple[str, ...]
    files: tuple[ModelFile, ...]
    consumers: tuple[Resource, ...]


@dataclass(frozen=True)
class Registration:
    source: str
    proof: str
    pins: tuple[PinnedFile, ...]
    variants: tuple[RegisteredVariant, ...]
    verified: bool = False
    failure: Problem | None = None
    import_links: Members = ()


@dataclass(frozen=True, slots=True)
class ImportedVariant:
    store: str
    model: Resource
    variant: Resource


def completed_import(models: Models, job: Job, *, verify_files: bool = False) -> ImportedVariant:
    """Resolve a successful import by the exact registration step output."""
    if (
        job.state != JobState.SUCCEEDED
        or job.review.operation != IMPORT
        or job.review.store != models.store
        or len(job.review.steps) != len(job.progress)
    ):
        raise Problem(Reason.CHANGED, "Job is not a completed import for this store", job.id)
    outputs = [
        (step.target, dict(progress.outputs))
        for step, progress in zip(job.review.steps, job.progress, strict=True)
        if step.kind == REGISTER and progress.state == "succeeded"
    ]
    if len(outputs) != 1:
        raise Problem(Reason.MISSING, "Exact import registration output is unavailable", job.id)
    destination, output = outputs[0]
    key, proof = output.get("model"), output.get("proof")
    if not isinstance(key, str) or not isinstance(proof, str):
        raise Problem(Reason.MISSING, "Exact import registration output is unavailable", job.id)
    model = models.registered_model(key, proof)
    if (
        len(model.inputs) != 1
        or model.inputs[0][0] != "variant"
        or document(model.payload.encode()).get("source") != destination
    ):
        raise Problem(Reason.CHANGED, "Imported model no longer matches the registered target", key)
    variant = models.catalog.get(model.inputs[0][1])
    if variant.kind != Kind.VARIANT:
        raise Problem(Reason.CHANGED, "Imported variant is unavailable", variant.id)
    if verify_files:
        observed = registration(models, model.id, verify=True)
        if observed.failure:
            raise observed.failure
        if not observed.verified or tuple(v.record for v in observed.variants) != (variant,):
            raise Problem(Reason.CHANGED, "Imported files changed during verification", variant.id)
    return ImportedVariant(models.store, model, variant)


def _file(catalog: Resources, name: str, key: str, *, imported: bool) -> ModelFile:
    artifact = catalog.get(key)
    if artifact.kind != Kind.ARTIFACT:
        raise Problem(Reason.INVALID, "Expected a registered model file")
    payload = document(artifact.payload.encode())
    file = local_file(
        {**payload, "name": name, "ownership": "external"},
        require_hash=not imported or bool(artifact.ownership),
    )
    return replace(file, ownership="managed") if artifact.ownership else file


def _variant(
    catalog: Resources, key: str, presentation: object, *, imported: bool
) -> RegisteredVariant:
    variant = catalog.get(key)
    payload = document(variant.payload.encode())
    format_name = payload.get("format")
    architecture = payload.get("architecture")
    quantization = payload.get("quantization")
    if (
        variant.kind != Kind.VARIANT
        or not variant.inputs
        or not isinstance(format_name, str)
        or not (architecture is None or isinstance(architecture, str))
        or not isinstance(quantization, list)
        or not all(isinstance(value, str) for value in quantization)
    ):
        raise Problem(Reason.INVALID, "Incomplete variant registration")
    description = registered_variant_name(presentation, key, variant.label)
    return RegisteredVariant(
        variant,
        description.name,
        description.preparer,
        format_name,
        architecture,
        tuple(quantization),
        tuple(_file(catalog, name, target, imported=imported) for name, target in variant.inputs),
        catalog.consumers(key),
    )


def registration(models: Models, key: str, *, verify: bool = False) -> Registration:
    model = models.catalog.get(key)
    payload = document(model.payload.encode())
    source, proof, pins = payload.get("source"), payload.get("proof"), payload.get("pins")
    if (
        model.kind != Kind.MODEL
        or not model.inputs
        or not isinstance(source, str)
        or not isinstance(proof, str)
        or not isinstance(pins, str)
    ):
        raise Problem(Reason.INVALID, "Incomplete model registration")
    remote: tuple[PinnedFile, ...] = ()
    imported = pins.startswith("{")
    links: Members = ()
    if imported:
        links = tuple((name, target) for name, target in read_import_members(pins) if target)
    else:
        remote = read_manifest(('{"schema":1,"files":' + pins + "}").encode())
    variants = tuple(
        _variant(models.catalog, target, payload.get("presentation"), imported=imported)
        for _, target in model.inputs
    )
    result = Registration(source, proof, remote, variants, import_links=links)
    if not verify:
        return result
    try:
        expected, scan = models.inspect_model(key)
    except Problem as error:
        return replace(result, failure=error)
    if scan.blockers or proof != expected or proof != digest(asdict(scan)):
        failure = Problem(Reason.CHANGED, "; ".join(scan.blockers) or "Registered files changed")
        return replace(result, failure=failure)
    return replace(result, verified=True)

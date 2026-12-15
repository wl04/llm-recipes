"""Immutable projector sources, independent of the operator's original manifest path."""

from dataclasses import asdict

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.models.sources import PinnedFile, read_manifest
from llm_recipes.domain.contracts import Problem, Reason, canonical, digest


def projector_record(files: tuple[PinnedFile, ...]) -> Resource:
    if len(files) != 1 or not files[0].name.endswith(".gguf"):
        raise Problem(Reason.INVALID, "Select a manifest with one GGUF projector")
    file = files[0]
    payload = {"schema": 1, "files": [asdict(file)]}
    key = "projector:" + digest(payload)
    return Resource(key, Kind.PROJECTOR_PIN, file.name, canonical(payload))


def projector_pin(record: Resource) -> PinnedFile:
    files = read_manifest(record.payload.encode())
    if projector_record(files) != record:
        raise Problem(Reason.CHANGED, "Projector pin identity changed")
    return files[0]

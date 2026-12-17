"""Queue model imports and prepare pinned cache fixtures without network access."""

from dataclasses import asdict
from hashlib import sha256
from pathlib import Path

from llm_recipes.application.contracts import Receipt, Workspace
from llm_recipes.application.models.importing import import_request
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.bootstrap import Launcher
from llm_recipes.domain.contracts import canonical


def queue_import(app: Launcher, source: Path, key: str, *, name: str = "") -> Receipt:
    operations = app.operations(spawn=lambda *_: None)
    review = operations.preview(
        import_request((source,), "symlink", name=name), app.observe(Workspace.MODELS)
    )
    receipt = operations.approve(review, key)
    assert isinstance(receipt, Receipt)
    return receipt


def pinned_manifest(path: Path, files: dict[str, bytes]) -> tuple[PinnedFile, ...]:
    pins = tuple(
        PinnedFile(name, f"https://test.invalid/{name}", len(payload), sha256(payload).hexdigest())
        for name, payload in files.items()
    )
    path.write_text(canonical({"schema": 1, "files": [asdict(pin) for pin in pins]}))
    return pins


def cached_manifest(app: Launcher, path: Path, files: dict[str, bytes]) -> Path:
    directory = app.store.roots.data / "blobs"
    directory.mkdir(mode=0o700, exist_ok=True)
    for pin in pinned_manifest(path, files):
        blob = directory / pin.sha256
        blob.write_bytes(files[pin.name])
        blob.chmod(0o600)
    return path

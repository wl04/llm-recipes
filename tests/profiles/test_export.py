import fcntl
import os
import stat
from dataclasses import replace
from functools import partial
from pathlib import Path
from uuid import uuid4

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.profiles import Profile
from llm_recipes.application.profiles.portable import export_profile
from llm_recipes.application.profiles.workspace import ProfileWorkspace
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure import profile_files
from llm_recipes.infrastructure.database.catalog import Catalog
from tests.database.test_catalog import catalog as catalog
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.profiles.test_portability import exported


@pytest.fixture
def workspace(tmp_path: Path) -> tuple[ProfileWorkspace, Profile]:
    app, profile = selected(tmp_path, External(), pinned=True)
    return replace(
        app.editor(),
        inspect_file=partial(profile_files.export_destination, app.store),
        replace_file=partial(profile_files.replace_profile, app.store),
    ), profile


@pytest.fixture
def destination(catalog: Catalog, tmp_path: Path) -> Path:
    path = tmp_path / "profile.json"
    profile_files.write_profile(catalog.store, path, exported(catalog))
    return path


def test_replace_export_publishes_exact_revision_only_after_confirmation(
    workspace: tuple[ProfileWorkspace, Profile], tmp_path: Path
) -> None:
    service, profile = workspace
    path = tmp_path / "profile.json"
    assert service.destination(path) is None
    service.export(profile.id, profile.revision, path)
    original = path.stat()
    proof = service.destination(path)
    assert proof
    assert str(tmp_path) not in proof
    edited = service.profiles.edit(profile.id, profile.revision, replace(profile.draft, port=6000))

    with pytest.raises(Problem) as conflict:
        service.export(edited.id, edited.revision, path)
    with pytest.raises(Problem) as stale:
        service.replace_export(profile.id, profile.revision, path, proof)
    assert service.destination(path) == proof
    service.replace_export(edited.id, edited.revision, path, proof)

    assert conflict.value.reason == Reason.CONFLICT
    assert stale.value.reason == Reason.CHANGED
    assert path.read_bytes() == export_profile(service.profiles, edited.id, edited.revision)
    assert path.stat().st_ino != original.st_ino
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert service.destination(path) != proof
    with pytest.raises(Problem) as replay:
        service.replace_export(edited.id, edited.revision, path, proof)
    assert replay.value.reason == Reason.CHANGED


@pytest.mark.parametrize(
    "change", ["missing", "rewritten", "unrelated", "replaced", "renamed", "permission"]
)
def test_replace_profile_preserves_destination_when_proof_is_stale(
    catalog: Catalog, destination: Path, change: str
) -> None:
    content = destination.read_bytes()
    proof = profile_files.export_destination(catalog.store, destination)
    assert proof
    match change:
        case "missing":
            destination.unlink()
        case "rewritten":
            destination.write_bytes(content.replace(b"Example", b"Altered"))
        case "unrelated":
            destination.write_bytes(b"another document")
        case "replaced":
            other = destination.with_suffix(".new")
            profile_files.write_profile(catalog.store, other, content)
            other.replace(destination)
        case "renamed":
            destination = destination.rename(destination.with_suffix(".renamed"))
        case "permission":
            destination.chmod(0o640)
    before = destination.read_bytes() if destination.exists() else None
    entries = set(destination.parent.iterdir())

    with pytest.raises(Problem) as error:
        profile_files.replace_profile(catalog.store, destination, content, proof)

    assert error.value.reason == Reason.CHANGED
    assert set(destination.parent.iterdir()) == entries
    assert (destination.read_bytes() if destination.exists() else None) == before


@pytest.mark.parametrize("case", ["other", "extra", "schema", "duplicate", "oversized"])
def test_export_destination_refuses_unrecognized_documents(
    catalog: Catalog, destination: Path, case: str
) -> None:
    record = document(destination.read_bytes())
    unrelated = {
        "other": b"{}",
        "extra": canonical({**record, "note": "unrelated"}).encode(),
        "schema": canonical({**record, "schema": 2}).encode(),
        "duplicate": b'{"schema":1,' + destination.read_bytes()[1:],
        "oversized": destination.read_bytes() + b" " * (1 << 20),
    }[case]
    destination.write_bytes(unrelated)

    with pytest.raises(Problem):
        profile_files.export_destination(catalog.store, destination)

    assert destination.read_bytes() == unrelated


@pytest.mark.parametrize("root", ["authority", "state", "config", "data", "cache"])
def test_export_destination_refuses_protected_storage(catalog: Catalog, root: str) -> None:
    store = catalog.store
    parent: Path = store.authority if root == "authority" else getattr(store.roots, root)
    parent.mkdir(parents=True, exist_ok=True)
    path = parent / "profile.json"

    with pytest.raises(Problem) as error:
        profile_files.export_destination(store, path)

    assert error.value.reason == Reason.DENIED
    assert not path.exists()


def test_export_destination_refuses_registered_external_artifact(
    catalog: Catalog, destination: Path
) -> None:
    record = Resource(
        str(uuid4()), Kind.ARTIFACT, "external", canonical({"path": str(destination)})
    )
    catalog.publish((record,))

    with pytest.raises(Problem) as error:
        profile_files.export_destination(catalog.store, destination)

    assert error.value.reason == Reason.DENIED


@pytest.mark.parametrize(
    "case",
    [
        "symlink",
        "dangling",
        "alias",
        "traversal",
        "hardlink",
        "fifo",
        "directory",
        "readonly",
        "writable",
        "missing_parent",
        "unsafe_parent",
        "readonly_parent",
        "unsafe_ancestor",
    ],
)
def test_export_destination_never_treats_unsafe_paths_as_absent(
    catalog: Catalog, destination: Path, case: str
) -> None:
    parent = destination.parent / "exports"
    parent.mkdir(mode=0o700)
    target = parent / "target"
    match case:
        case "symlink":
            target.symlink_to(destination)
        case "dangling":
            target.symlink_to(parent / "absent")
        case "alias":
            target.symlink_to(parent)
            target /= "absent"
        case "traversal":
            target = parent / ".." / "absent"
        case "hardlink":
            target.hardlink_to(destination)
        case "fifo":
            os.mkfifo(target)
        case "directory":
            target.mkdir()
        case "readonly" | "writable":
            target.write_bytes(destination.read_bytes())
            target.chmod(0o400 if case == "readonly" else 0o666)
        case "missing_parent":
            target /= "missing"
        case "unsafe_parent":
            parent.chmod(0o777)
        case "readonly_parent":
            parent.chmod(0o500)
        case "unsafe_ancestor":
            target.mkdir(mode=0o700)
            target /= "missing"
            parent.chmod(0o777)

    with pytest.raises(Problem):
        profile_files.export_destination(catalog.store, target)


def test_replace_profile_refuses_concurrent_publisher(catalog: Catalog, destination: Path) -> None:
    proof = profile_files.export_destination(catalog.store, destination)
    assert proof
    fd = os.open(destination.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(Problem) as error:
            profile_files.replace_profile(
                catalog.store, destination, destination.read_bytes(), proof
            )
    finally:
        os.close(fd)

    assert error.value.reason == Reason.BLOCKED
    assert profile_files.export_destination(catalog.store, destination) == proof


@pytest.mark.parametrize("fault", ["changed", "staged", "file_sync", "dir_sync", "interrupt"])
def test_replace_profile_preserves_evidence_on_publication_failure(
    catalog: Catalog, destination: Path, monkeypatch: pytest.MonkeyPatch, fault: str
) -> None:
    store = catalog.store
    proof = profile_files.export_destination(store, destination)
    assert proof
    original = destination.read_bytes()
    updated = original.replace(b"Example", b"Updated")
    entries = set(destination.parent.iterdir())
    sync = os.fsync

    def interrupt(fd: int) -> None:
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if fault == "changed" and not directory:
            destination.write_bytes(b"another writer")
        if fault == "staged" and not directory:
            (staged,) = set(destination.parent.iterdir()) - entries
            staged.write_bytes(b"unexpected bytes")
        if fault == ("dir_sync" if directory else "file_sync"):
            raise OSError("interrupted")
        if fault == "interrupt" and directory:
            raise KeyboardInterrupt
        sync(fd)

    monkeypatch.setattr(os, "fsync", interrupt)
    with pytest.raises(Problem) as error:
        profile_files.replace_profile(store, destination, updated, proof)

    extra = set(destination.parent.iterdir()) - entries
    if fault in ("dir_sync", "interrupt"):
        assert error.value.reason == Reason.UNCERTAIN
        assert destination.read_bytes() == updated
        assert not extra
    else:
        assert error.value.reason == (
            Reason.UNAVAILABLE if fault == "file_sync" else Reason.CHANGED
        )
        assert destination.read_bytes() == (b"another writer" if fault == "changed" else original)
        (partial_file,) = extra
        assert stat.S_IMODE(partial_file.stat().st_mode) == 0o600
        assert partial_file.read_bytes() == (b"unexpected bytes" if fault == "staged" else updated)

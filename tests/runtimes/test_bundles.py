import hashlib
import os
import py_compile
import shutil
import stat
from pathlib import Path

import pytest

from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.images import packaged
from llm_recipes.infrastructure.images.bundles import LocalBundles
from llm_recipes.infrastructure.images.packaged import PackagedBundles

PLATFORM = "linux/amd64"
FILES = {
    "Dockerfile": ("build", b"FROM scratch"),
    "src/main": ("context", b"data"),
    "serve/start": ("helper", b"start"),
    "serve/chat": ("template", b"{{text}}"),
    "deps.lock": ("lock", b"pin"),
    "tools/check.py": ("context", b"pass\n"),
}


def write_manifest(source: Path, **changes: object) -> str:
    manifest: dict[str, object] = {
        "schema": 1,
        "interface": 1,
        "family": "strata",
        "release": "1.2",
        "platform": PLATFORM,
        "architecture": "gfx1100",
        "features": ["mtp"],
        "compatibility": "strata-v1",
        "bases": ["example.org/rocm@sha256:" + "a" * 64],
        "files": [
            {
                "role": role,
                "path": path,
                "mode": 0o755 if role == "helper" else 0o644,
                "size": len(content),
                "sha256": hashlib.sha256(content).hexdigest(),
            }
            for path, (role, content) in FILES.items()
        ],
    }
    manifest.update(changes)
    raw = canonical(manifest).encode()
    (source / "manifest.json").write_bytes(raw)
    (source / "manifest.json").chmod(0o644)
    return hashlib.sha256(raw).hexdigest()


@pytest.fixture
def source(tmp_path: Path) -> Path:
    root = tmp_path / "staged"
    for name, (role, content) in FILES.items():
        path = root / name
        path.parent.mkdir(exist_ok=True, parents=True)
        path.write_bytes(content)
        path.chmod(0o755 if role == "helper" else 0o644)
    return root


@pytest.fixture
def bundles(tmp_path: Path) -> LocalBundles:
    return LocalBundles(tmp_path / "managed", PLATFORM)


def test_inspect_binds_exact_inputs_without_publishing_when_reviewing_offline(
    source: Path, bundles: LocalBundles, tmp_path: Path
) -> None:
    expected = write_manifest(source)

    bundle = bundles.inspect(source, expected)
    review = bundle.review("store", offline=True)

    assert not (tmp_path / "managed").exists()
    assert bundle.features == ("mtp",)
    assert review.target == expected
    assert review.claims == ("bundle:" + expected,)
    (step,) = review.steps
    assert step.kind == "materialize-bundle"
    assert dict(step.inputs)["source"] == str(source)
    assert dict(step.inputs)["sha256"] == expected
    assert (
        step.size
        == sum(len(content) for _, content in FILES.values())
        + (source / "manifest.json").stat().st_size
    )
    review.require("store", review.digest)


def test_materialize_resolves_sealed_closure_when_source_and_cwd_disappear(
    source: Path, bundles: LocalBundles, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = write_manifest(source)
    monkeypatch.chdir(tmp_path)

    result = bundles.materialize(source, expected)
    assert bundles.materialize(source, expected) == result
    shutil.rmtree(source)

    assert result.source == tmp_path / "managed" / expected
    assert bundles.verify(expected) == result
    for name, (role, content) in FILES.items():
        path = bundles.path(expected, name)
        assert path == result.source / name
        assert path.read_bytes() == content
        assert stat.S_IMODE(path.stat().st_mode) == (0o555 if role == "helper" else 0o444)
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o555
    with pytest.raises(Problem):
        bundles.path(expected, "../serve/start")
    with pytest.raises(Problem):
        bundles.path(expected, "undeclared")


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("interface", 2),
        ("interface", True),
        ("platform", "linux/arm64"),
        ("schema", 2),
        ("features", ["mtp", "mtp"]),
        ("compatibility", None),
        ("bases", ["example.org/rocm:latest"]),
        ("extra", "secret"),
        ("files", []),
    ],
)
def test_inspect_rejects_unusable_manifest_when_schema_or_compatibility_invalid(
    source: Path, bundles: LocalBundles, field: str, value: object
) -> None:
    expected = write_manifest(source, **{field: value})

    with pytest.raises(Problem) as error:
        bundles.inspect(source, expected)

    assert error.value.reason in (Reason.INVALID, Reason.UNSUPPORTED)
    assert "secret" not in error.value.detail


@pytest.mark.parametrize(
    "alias",
    [
        "/path",
        "../x",
        "x//y",
        "x/./y",
        "x\\y",
        "Dockerfile",
        "dockerfile",
        "Dockerfile/x",
        "MANIFEST.JSON",
    ],
)
def test_inspect_rejects_paths_when_unsafe_or_colliding(
    source: Path, bundles: LocalBundles, alias: str
) -> None:
    entry = {"path": "Dockerfile", "role": "build", "mode": 0o644, "size": 0, "sha256": "f" * 64}
    expected = write_manifest(source, files=[entry, dict(entry, path=alias, role="helper")])

    with pytest.raises(Problem) as error:
        bundles.inspect(source, expected)

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize(
    "change",
    [
        "missing",
        "extra",
        "extra-dir",
        "hardlink",
        "symlink",
        "fifo",
        "mode",
        "size",
        "digest",
        "directory-link",
        "manifest-link",
    ],
)
def test_materialize_leaves_no_partial_publication_when_inventory_changes(
    source: Path, bundles: LocalBundles, tmp_path: Path, change: str
) -> None:
    expected = write_manifest(source)
    bundles.inspect(source, expected)
    helper = source / "serve/start"
    match change:
        case "missing":
            helper.unlink()
        case "extra":
            (source / "secret").touch()
        case "extra-dir":
            (source / "extra").mkdir()
        case "hardlink":
            (tmp_path / "alias").hardlink_to(helper)
        case "symlink" | "manifest-link" | "directory-link":
            target = {
                "symlink": helper,
                "manifest-link": source / "manifest.json",
                "directory-link": source / "serve",
            }[change]
            target.symlink_to(target.rename(tmp_path / "moved"))
        case "fifo":
            helper.unlink()
            os.mkfifo(helper)
        case "mode":
            helper.chmod(0o644)
        case "size":
            helper.write_bytes(b"")
        case "digest":
            helper.write_bytes(b"other")

    with pytest.raises(Problem):
        bundles.materialize(source, expected)

    assert not list((tmp_path / "managed").glob("*"))


def test_materialize_rejects_untrusted_digest_when_manifest_bytes_change(
    source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(source)
    path = source / "manifest.json"
    path.write_bytes(path.read_bytes() + b"\n")

    with pytest.raises(Problem) as error:
        bundles.materialize(source, expected)

    assert error.value.reason == Reason.CHANGED


def test_path_rechecks_closure_when_another_input_changes(
    source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(source)
    installed = bundles.materialize(source, expected)
    lock = installed.source / "deps.lock"
    lock.chmod(0o644)
    lock.write_bytes(b"bad")
    lock.chmod(0o444)

    with pytest.raises(Problem) as error:
        bundles.path(expected, "serve/start")
    with pytest.raises(Problem):
        bundles.materialize(source, expected)

    assert error.value.reason == Reason.CHANGED
    assert lock.read_bytes() == b"bad"


@pytest.mark.parametrize("collision", ["empty", "link", "parent-link"])
def test_materialize_preserves_foreign_target_when_publication_collides(
    source: Path, bundles: LocalBundles, tmp_path: Path, collision: str
) -> None:
    expected = write_manifest(source)
    root = tmp_path / "managed"
    foreign = tmp_path / "foreign"
    foreign.mkdir()
    if collision == "parent-link":
        root.symlink_to(foreign)
    else:
        root.mkdir()
        if collision == "empty":
            (root / expected).mkdir()
        else:
            (root / expected).symlink_to(foreign)

    with pytest.raises(Problem):
        bundles.materialize(source, expected)

    assert not list(foreign.iterdir())
    assert not list((root / expected).glob("*"))


@pytest.fixture
def packaged_source(source: Path, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    package = tmp_path / "site-packages" / "llm_recipes"
    contexts = package / "runtime_contexts"
    contexts.mkdir(parents=True)
    destination = source.rename(contexts / "strata")
    monkeypatch.setattr(packaged, "files", lambda _: package)
    return destination


def test_packaged_inspect_checks_inventory_without_writes_when_installer_changes_modes(
    packaged_source: Path, bundles: LocalBundles, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    expected = write_manifest(packaged_source)
    helper = packaged_source / "serve/start"
    helper.chmod(0o644)
    monkeypatch.chdir(tmp_path)

    bundle = PackagedBundles(bundles).inspect("strata", expected)

    assert bundle.source == packaged_source
    assert bundle.sha256 == expected
    assert {item.path: item.mode for item in bundle.files}["serve/start"] == 0o755
    assert stat.S_IMODE(helper.stat().st_mode) == 0o644
    assert not (tmp_path / "managed").exists()


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ("manifest", Reason.CHANGED),
        ("same size bytes", Reason.CHANGED),
        ("missing", Reason.MISSING),
        ("undeclared", Reason.INVALID),
        ("symlink", Reason.INVALID),
    ],
)
def test_packaged_inspect_refuses_context_when_inventory_changes(
    packaged_source: Path, bundles: LocalBundles, change: str, reason: Reason
) -> None:
    expected = write_manifest(packaged_source)
    target = packaged_source / "src/main"
    if change == "manifest":
        write_manifest(packaged_source, release="1.3")
    elif change == "same size bytes":
        target.write_bytes(b"fake")
    elif change == "missing":
        target.unlink()
    elif change == "undeclared":
        (packaged_source / "extra").touch()
    elif change == "symlink":
        alternate = target.rename(packaged_source.parent / "alternate")
        target.symlink_to(alternate)

    with pytest.raises(Problem) as error:
        PackagedBundles(bundles).inspect("strata", expected)

    assert error.value.reason == reason


def test_packaged_inspect_refuses_manifest_when_family_differs(
    packaged_source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(packaged_source, family="tabbyapi")

    with pytest.raises(Problem) as error:
        PackagedBundles(bundles).inspect("strata", expected)

    assert error.value.reason == Reason.CHANGED


def test_packaged_inspect_refuses_requested_family_when_not_a_bundled_family(
    packaged_source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(packaged_source)

    with pytest.raises(Problem) as error:
        PackagedBundles(bundles).inspect("strata/../strata", expected)

    assert error.value.reason == Reason.INVALID


def test_packaged_publish_normalizes_and_seals_when_installer_changes_modes(
    packaged_source: Path, tmp_path: Path
) -> None:
    expected = write_manifest(packaged_source)
    (packaged_source / "serve/start").chmod(0o644)
    managed = tmp_path / "managed"
    local = LocalBundles(managed, PLATFORM, store="test-store")
    bundles = PackagedBundles(local)

    published, receipt = bundles.publish("strata", expected)
    again, reused_receipt = bundles.publish("strata", expected)
    shutil.rmtree(packaged_source)

    assert published == again == local.verify(expected)
    assert published.source == managed / expected
    assert receipt
    assert receipt == local.ownership(published)
    assert reused_receipt is None
    assert stat.S_IMODE((published.source / "serve/start").stat().st_mode) == 0o555
    assert stat.S_IMODE((published.source / "manifest.json").stat().st_mode) == 0o444


def test_packaged_publish_refuses_corrupt_resources_when_managed_copy_exists(
    packaged_source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(packaged_source)
    original = bundles.materialize(packaged_source, expected)
    (packaged_source / "src/main").write_bytes(b"fake")

    with pytest.raises(Problem) as error:
        PackagedBundles(bundles).publish("strata", expected)

    assert error.value.reason == Reason.CHANGED
    assert bundles.verify(expected) == original


def test_packaged_publish_preserves_unverified_target_when_destination_exists(
    packaged_source: Path, bundles: LocalBundles, tmp_path: Path
) -> None:
    expected = write_manifest(packaged_source)
    target = tmp_path / "managed" / expected
    target.mkdir(parents=True)
    inode = target.stat().st_ino

    with pytest.raises(Problem) as error:
        PackagedBundles(bundles).publish("strata", expected)

    assert error.value.reason == Reason.MISSING
    assert target.stat().st_ino == inode
    assert not list(target.iterdir())


def test_packaged_publish_copies_bytes_when_installer_hard_links_resources(
    packaged_source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(packaged_source)
    cached = packaged_source.parent / "cached"
    cached.hardlink_to(packaged_source / "serve/start")

    published, _ = PackagedBundles(bundles).publish("strata", expected)

    assert (published.source / "serve/start").stat().st_nlink == 1
    assert stat.S_IMODE(cached.stat().st_mode) == 0o755


def test_packaged_publish_excludes_bytecode_when_installer_compiles_helper(
    packaged_source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(packaged_source)
    py_compile.compile(str(packaged_source / "tools/check.py"), doraise=True)

    published, _ = PackagedBundles(bundles).publish("strata", expected)

    assert not (published.source / "tools/__pycache__").exists()


def test_packaged_inspect_refuses_undeclared_file_when_hidden_in_bytecode_cache(
    packaged_source: Path, bundles: LocalBundles
) -> None:
    expected = write_manifest(packaged_source)
    cache = packaged_source / "tools/__pycache__"
    cache.mkdir()
    (cache / "undeclared.cpython-314.pyc").touch()

    with pytest.raises(Problem) as error:
        PackagedBundles(bundles).inspect("strata", expected)

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize(
    ("family", "expected"),
    [
        ("strata", "fe0fa22683379362fa8d8a8818e9b90199abeea336832ff6ff942b3270a84768"),
        ("tabbyapi", "a1cfdf59e516fa8b4d9e1310e6988949853183f349f545c547517b857ea1a604"),
        ("radiance", "071f9821485d201a7ec6fd553a846e8ee12322af3d3d198efcac2698963bfeff"),
    ],
)
def test_packaged_inspect_matches_documented_pin_when_using_package_resources(
    bundles: LocalBundles,
    family: str,
    expected: str,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.chdir(tmp_path)

    bundle = PackagedBundles(bundles).inspect(family, expected)

    assert bundle.family == family
    assert bundle.sha256 == expected

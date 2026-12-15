import json
import os
import stat
from dataclasses import asdict, replace
from hashlib import sha256
from pathlib import Path
from uuid import UUID, uuid4

import pytest

from llm_recipes.application.benchmarking import Evidence, Metric, Plan, Preset
from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import Connection, InstanceKey
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.infrastructure.reports import Reports

INTENT = "4ef9fa10-bc91-47db-9ab4-b7cc37d06f38"
KEY = f"report:{UUID(INTENT).hex}"
PLAN = Plan(
    "fixture",
    "1",
    Preset("small", ("lookup",), "one request"),
    Connection(
        InstanceKey("endpoint", "daemon", "container"),
        "http://127.0.0.1:8080",
        "demo",
        2048,
        None,
        (),
    ),
    ("tool", "--private-argument"),
    "/private/tool",
)
RESULT = Evidence("complete", 7, "demo", ("lookup",), (Metric("delay", 0.25, "s", 1, "clock"),))
RAW = b'{"sensitive":"native only"}'
IDENTITY = (
    ("model", "demo"),
    ("native_sha256", sha256(RAW).hexdigest()),
    ("step_sha256", "a" * 64),
)


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    store = Store(Roots.resolve(), tmp_path / "authority")
    return Catalog(store, store.initialize())


def reopen(catalog: Catalog) -> Reports:
    return Reports(catalog.store.roots.data, catalog.identity, catalog)


@pytest.fixture
def reports(catalog: Catalog) -> Reports:
    return reopen(catalog)


def private(path: Path, raw: bytes = RAW) -> None:
    path.touch(mode=0o600, exist_ok=False)
    path.write_bytes(raw)


@pytest.fixture
def directory(reports: Reports) -> Path:
    folder = reports.create(INTENT)
    private(folder / "results.json")
    return folder


def publish(reports: Reports) -> Resource:
    assert reports.native(INTENT) == RAW
    return reports.publish(INTENT, PLAN, RESULT, IDENTITY, (), 0)


def test_create_reserves_private_directory_only_once(reports: Reports, catalog: Catalog) -> None:
    folder = reports.create(INTENT)

    assert folder == catalog.store.roots.data / "reports" / UUID(INTENT).hex
    assert not list(folder.iterdir())
    assert stat.S_IMODE(folder.stat().st_mode) == 0o700
    assert stat.S_IMODE(folder.parent.stat().st_mode) == 0o700
    with pytest.raises(Problem):
        reopen(catalog).create(INTENT)


def test_create_refuses_aliased_root(reports: Reports, catalog: Catalog, tmp_path: Path) -> None:
    outside = tmp_path / "unrelated"
    outside.mkdir(mode=0o700)
    (catalog.store.roots.data / "reports").symlink_to(outside)

    with pytest.raises(Problem):
        reports.create(INTENT)
    assert not list(outside.iterdir())


def test_create_preserves_all_uncommitted_attempts_at_limit(reports: Reports) -> None:
    attempts = {reports.create(str(uuid4())) for _ in range(32)}

    with pytest.raises(Problem) as refusal:
        reports.create(INTENT)

    assert refusal.value.reason == Reason.BLOCKED
    assert all(folder.is_dir() for folder in attempts)


def test_publish_binds_public_envelope_and_profile_without_instance(
    reports: Reports,
    catalog: Catalog,
    directory: Path,
) -> None:
    profile = Resource("profile-id", Kind.PROFILE, "demo", "{}")
    catalog.publish((profile,))
    private(directory / "telemetry.jsonl", b'{"sample":1}\n')
    assert reports.native(INTENT) == RAW
    edges = (("profile", profile.id),)

    record = reports.publish(INTENT, PLAN, RESULT, IDENTITY, edges, 0)

    assert record.id == KEY
    assert record.kind == Kind.REPORT
    assert catalog.consumers(profile.id) == (record,)
    assert record.payload == (directory / "benchmark.json").read_text()
    assert record.payload == canonical(
        {
            "provider": "fixture",
            "version": "1",
            "schema": 1,
            "preset": "small",
            "requested": ["lookup"],
            "identity": dict(IDENTITY),
            "result": asdict(RESULT),
            "artifacts": ["benchmark.json", "execution.log", "results.json", "telemetry.jsonl"],
        }
    )
    assert json.loads((directory / "execution.log").read_bytes()) == {
        "code": 0,
        "outcome": "complete",
    }
    assert "native only" not in repr(record)
    assert "private" not in repr(record)
    assert reopen(catalog).recover(INTENT) == record
    assert reopen(catalog).show(KEY) == record


def test_publish_preserves_failed_attempt_without_native_result(
    reports: Reports, catalog: Catalog
) -> None:
    folder = reports.create(INTENT)
    with pytest.raises(Problem) as absence:
        reports.native(INTENT)
    assert absence.value.reason == Reason.MISSING

    record = reports.publish(INTENT, PLAN, Evidence("failed"), (("native_sha256", None),), (), None)

    assert json.loads(record.payload)["artifacts"] == ["benchmark.json", "execution.log"]
    assert json.loads((folder / "execution.log").read_bytes()) == {
        "code": None,
        "outcome": "failed",
    }
    assert reopen(catalog).recover(INTENT) == record


def test_publish_rejects_unknown_schema_metrics_but_retains_raw_evidence(
    reports: Reports,
    directory: Path,
    tmp_path: Path,
) -> None:
    assert reports.native(INTENT) == RAW
    target = tmp_path / "export"

    record = reports.publish(INTENT, PLAN, Evidence("unsupported", 999), IDENTITY, (), 1)
    reports.export(KEY, target)

    assert json.loads(record.payload)["result"]["metrics"] == []
    assert (target / "results.json").read_bytes() == (directory / "results.json").read_bytes()


def test_recover_never_adopts_files_after_catalog_failure(
    reports: Reports,
    catalog: Catalog,
    directory: Path,
) -> None:
    assert reports.native(INTENT) == RAW
    with pytest.raises(Problem):
        reports.publish(INTENT, PLAN, RESULT, IDENTITY, (("instance", "missing"),), 0)
    assert (directory / "benchmark.json").is_file()
    restarted = reopen(catalog)

    with pytest.raises(Problem) as error:
        restarted.recover(INTENT)
    assert error.value.reason == Reason.MISSING
    with pytest.raises(Problem):
        restarted.publish(INTENT, PLAN, RESULT, IDENTITY, (), 0)
    assert not catalog.list(Kind.REPORT)


def test_recover_distinguishes_missing_authority_from_absent_report(catalog: Catalog) -> None:
    catalog.store.authority.rename(catalog.store.authority.with_name("moved"))

    with pytest.raises(Problem) as error:
        reopen(catalog).recover(INTENT)

    assert error.value.reason != Reason.MISSING


def test_recover_refuses_unrelated_catalog_resource(catalog: Catalog) -> None:
    catalog.publish((Resource(KEY, Kind.PROFILE, "other", "{}"),))

    with pytest.raises(Problem) as error:
        reopen(catalog).recover(INTENT)

    assert error.value.reason != Reason.MISSING


@pytest.mark.parametrize("change", ["symlink", "hardlink", "public", "fifo", "oversize", "folder"])
def test_native_rejects_unsafe_outputs(reports: Reports, directory: Path, change: str) -> None:
    path = directory / "results.json"
    alias = directory.parent / "alias"
    if change == "symlink":
        path.rename(alias)
        path.symlink_to(alias)
    elif change == "hardlink":
        alias.hardlink_to(path)
    elif change == "public":
        path.chmod(0o644)
    elif change == "fifo":
        path.unlink()
        os.mkfifo(path, mode=0o600)
    elif change == "oversize":
        os.truncate(path, (16 << 20) + 1)
    else:
        directory.rename(alias)
        directory.mkdir(mode=0o700)
        private(path)

    with pytest.raises(Problem) as refusal:
        reports.native(INTENT)

    assert refusal.value.reason != Reason.MISSING


@pytest.mark.parametrize(
    "change", ["missing_digest", "mismatch", "removed", "replacement", "edit", "debug"]
)
def test_publish_rejects_unbound_results_or_private_identity(
    reports: Reports,
    directory: Path,
    change: str,
) -> None:
    path = directory / "results.json"
    assert reports.native(INTENT) == RAW
    identity: tuple[tuple[str, str], ...] = IDENTITY
    if change == "missing_digest":
        identity = ()
    elif change == "mismatch":
        identity = (("native_sha256", "0" * 64),)
    elif change == "removed":
        path.unlink()
    elif change == "replacement":
        path.rename(directory.parent / "previous")
        private(path)
    elif change == "edit":
        path.write_bytes(b"{}")
    else:
        identity += (("debug", "private text"),)

    with pytest.raises(Problem):
        reports.publish(INTENT, PLAN, RESULT, identity, (), 0)

    assert not (directory / "benchmark.json").exists()


@pytest.mark.parametrize(
    ("name", "size"),
    [
        ("telemetry.jsonl", 8 << 20),
        ("results.html", 16 << 20),
        ("unrelated", 0),
        ("execution.log", 0),
        ("benchmark.json", 0),
    ],
)
def test_publish_preserves_unexpected_or_excessive_files(
    reports: Reports,
    directory: Path,
    name: str,
    size: int,
) -> None:
    path = directory / name
    private(path)
    os.truncate(path, size + 1)

    with pytest.raises(Problem):
        publish(reports)

    assert path.stat().st_size == size + 1


def test_publish_refuses_unbounded_envelope(reports: Reports, directory: Path) -> None:
    assert reports.native(INTENT) == RAW
    result = replace(RESULT, warnings=("x" * (128 << 10),))

    with pytest.raises(Problem):
        reports.publish(INTENT, PLAN, result, IDENTITY, (), 0)

    assert not (directory / "benchmark.json").exists()


@pytest.mark.parametrize(
    "change", ["gone", "extra", "edit", "replaced", "alias", "public", "moved", "store"]
)
def test_recover_and_export_reject_changed_evidence(
    reports: Reports,
    catalog: Catalog,
    directory: Path,
    tmp_path: Path,
    change: str,
) -> None:
    publish(reports)
    service = reopen(catalog)
    if change == "gone":
        (directory / "execution.log").unlink()
    elif change == "extra":
        private(directory / "results.html")
    elif change == "edit":
        (directory / "results.json").write_bytes(b"{}")
    elif change == "replaced":
        path = directory / "benchmark.json"
        path.rename(tmp_path / "original")
        private(path, (tmp_path / "original").read_bytes())
    elif change == "alias":
        (tmp_path / "alias").hardlink_to(directory / "execution.log")
    elif change == "public":
        directory.chmod(0o755)
    elif change == "moved":
        directory.rename(tmp_path / "moved")
    else:
        service = Reports(catalog.store.roots.data, "foreign", catalog)
    target = tmp_path / "export"

    with pytest.raises(Problem) as error:
        service.recover(INTENT)
    assert error.value.reason != Reason.MISSING
    with pytest.raises(Problem):
        service.export(KEY, target)
    assert not target.exists()


def test_export_copies_only_verified_artifacts_privately(
    reports: Reports,
    directory: Path,
    tmp_path: Path,
) -> None:
    private(directory / "results.html", b"<script>untrusted</script>")
    private(directory / "telemetry.jsonl", b"{}\n")
    publish(reports)
    target = tmp_path / "export"
    assert not target.exists()

    reports.export(KEY, target)

    assert stat.S_IMODE(target.stat().st_mode) == 0o700
    assert sorted(p.name for p in target.iterdir()) == sorted(p.name for p in directory.iterdir())
    for file in target.iterdir():
        assert file.read_bytes() == (directory / file.name).read_bytes()
        assert stat.S_IMODE(file.stat().st_mode) == 0o600
        assert not file.samefile(directory / file.name)


@pytest.mark.parametrize("case", ["exists", "link", "parent", "traversal", "managed", "relative"])
def test_export_refuses_untrusted_or_existing_targets(
    reports: Reports,
    directory: Path,
    tmp_path: Path,
    case: str,
) -> None:
    publish(reports)
    outside = tmp_path / "outside"
    outside.mkdir(mode=0o700)
    target = tmp_path / "export"
    if case == "exists":
        target = outside
    elif case == "link":
        target.symlink_to(outside)
    elif case == "parent":
        target.symlink_to(outside)
        target = target / "subdir"
    elif case == "traversal":
        target = directory / ".." / "export"
    elif case == "managed":
        target = directory / "export"
    else:
        target = Path("relative")

    with pytest.raises(Problem):
        reports.export(KEY, target)

    assert not list(outside.iterdir())
    assert reports.show(KEY).id == KEY

import fcntl
import json
import os
import sqlite3
import subprocess
import sys
import tomllib
from pathlib import Path
from unittest.mock import mock_open, patch

import pytest

from llm_recipes.application.contracts import DataOrigin, StorageDecision, StoreStatus
from llm_recipes.bootstrap import launcher, storage_recovery
from llm_recipes.cli import main
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database import setup as storage_setup
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.infrastructure.rename import exclusive_between


def test_init_persists_selected_location_across_invocations(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    authority = tmp_path / "authority"
    data = tmp_path / 'AI [x] "quoted" \\ 📁' / "models"
    roots = Roots.resolve()

    assert main(["init", "--data", str(data), "--json"], authority=authority) == 0
    store_id = json.loads(capsys.readouterr().out)["result"]["store"]

    settings = roots.config / "settings.toml"
    assert tomllib.loads(settings.read_text()) == {"data": str(data)}
    assert settings.stat().st_mode & 0o777 == 0o600
    assert settings.parent.stat().st_mode & 0o777 == 0o700
    assert not roots.data.exists()
    assert main(["paths", "--json"], authority=authority) == 0
    assert json.loads(capsys.readouterr().out)["result"]["data"] == str(data)
    for options in ([], ["--data", str(data)]):
        assert main(["init", *options, "--json"], authority=authority) == 0
        assert json.loads(capsys.readouterr().out)["result"]["store"] == store_id
    assert Store(Roots.resolve(), authority).identity() == store_id


def test_init_keeps_global_override_transient_for_existing_cli_syntax(tmp_path: Path) -> None:
    data = tmp_path / "elsewhere"
    original = Roots.resolve()

    assert main(["--data", str(data), "init"], authority=tmp_path / "authority") == 0

    assert Roots.resolve() == original
    assert data.is_dir()


def test_init_rejects_different_selection_after_registration(tmp_path: Path) -> None:
    authority = tmp_path / "authority"
    first = tmp_path / "first"
    second = tmp_path / "second"
    assert main(["init", "--data", str(first)], authority=authority) == 0
    store = Store(Roots.resolve(), authority)
    original = store.identity()

    assert main(["init", "--data", str(second)], authority=authority) == 3

    assert Roots.resolve().data == first
    assert store.identity() == original
    assert not second.exists()


@pytest.mark.parametrize("kind", ["relative", "overlap", "nonempty", "symlink", "unsafe", "file"])
def test_init_leaves_storage_unclaimed_for_invalid_selection(tmp_path: Path, kind: str) -> None:
    roots = Roots.resolve()
    authority = tmp_path / "authority"
    target = tmp_path / "managed"
    if kind == "relative":
        target = Path("relative")
    elif kind == "overlap":
        target = roots.config / "models"
    elif kind == "nonempty":
        target.mkdir(mode=0o700)
        (target / "external").touch()
    elif kind == "symlink":
        target.symlink_to(tmp_path, target_is_directory=True)
        target /= "other"
    elif kind == "unsafe":
        target.mkdir(mode=0o700)
        target.chmod(0o777)
    else:
        target.touch()

    status = main(["init", "--data", str(target)], authority=authority)

    assert status in (2, 3)
    assert not authority.exists()
    assert not roots.state.exists()
    assert not (roots.config / "settings.toml").exists()


@pytest.mark.parametrize("matching", [False, True])
def test_init_preserves_user_settings_when_file_already_exists(
    tmp_path: Path, matching: bool
) -> None:
    roots = Roots.resolve()
    authority = tmp_path / "authority"
    roots.config.mkdir(parents=True, mode=0o700)
    settings = roots.config / "settings.toml"
    configured = tmp_path / "user choice"
    content = f'# kept by user\ndata = "{configured}"\n'
    settings.write_text(content)
    choice = configured if matching else tmp_path / "other"

    status = main(["init", "--data", str(choice)], authority=authority)

    assert status == (0 if matching else 3)
    assert settings.read_text() == content
    assert authority.exists() == matching
    assert choice.exists() == matching


def test_init_refuses_shadowed_selection_before_claiming_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_RECIPES_DATA", str(tmp_path / "override"))
    selected = tmp_path / "selected"

    status = main(["init", "--data", str(selected)], authority=tmp_path / "authority")

    assert status == 3
    assert "LLM_RECIPES_DATA" in capsys.readouterr().err
    assert not list(tmp_path.iterdir())


def test_init_refuses_two_data_options_without_writes(tmp_path: Path) -> None:
    first = tmp_path / "first"
    second = tmp_path / "second"

    status = main(
        ["--data", str(first), "init", "--data", str(second)], authority=tmp_path / "authority"
    )

    assert status == 2
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("label", ["ext4", None])
def test_preview_reports_available_space_on_existing_ancestor_without_writes(
    tmp_path: Path,
    label: str | None,
) -> None:
    setup = launcher(None, True, authority=tmp_path / "authority").storage_setup()
    data = tmp_path / "new" / "deep"

    device = tmp_path.stat().st_dev
    number = f"{os.major(device)}:{os.minor(device)}"
    mount = mock_open(read_data=f"10 1 {number} / / rw - ext4 /dev/fake rw\n".encode())
    if label is None:
        mount.side_effect = PermissionError
    with patch("llm_recipes.infrastructure.database.setup.open", mount, create=True):
        preview = setup.preview(data)

    assert preview.path == data
    assert preview.available >= 0
    assert preview.filesystem == label
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("change", ["parent", "nonempty", "authority", "settings"])
def test_initialize_rechecks_selection_before_saving_storage(tmp_path: Path, change: str) -> None:
    authority = tmp_path / "authority"
    setup = launcher(None, True, authority=authority).storage_setup()
    parent = tmp_path / "drive"
    parent.mkdir(mode=0o700)
    preview = setup.preview(parent / "models")
    settings = Roots.resolve().config / "settings.toml"
    if change == "parent":
        parent.rename(tmp_path / "original")
        parent.mkdir(mode=0o700)
    elif change == "nonempty":
        preview.path.mkdir(mode=0o700)
        (preview.path / "foreign").touch()
    elif change == "authority":
        authority.mkdir(mode=0o700)
    else:
        settings.parent.mkdir(parents=True, mode=0o700)
        settings.write_text('data = "/other"')

    with pytest.raises(Problem) as failure:
        setup.initialize(preview)

    assert failure.value.reason in (Reason.CONFLICT, Reason.CHANGED)
    assert not (authority / "registration.json").exists()
    assert not Roots.resolve().state.exists()
    if change == "settings":
        assert settings.read_text() == 'data = "/other"'
    else:
        assert not settings.exists()


@pytest.mark.parametrize("race", [False, True])
def test_init_recovers_unpublished_choice_without_replacing_other_settings(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, race: bool
) -> None:
    choice = tmp_path / "AI"
    authority = tmp_path / "authority"
    settings = Roots.resolve().config / "settings.toml"
    args = ["init", "--data", str(choice)]

    def interrupt(directory: int, name: str, destination: str) -> None:
        if race:
            settings.write_text('data = "/other"')
        raise OSError("publication interrupted")

    with monkeypatch.context() as patch:
        patch.setattr("llm_recipes.infrastructure.database.setup.exclusive", interrupt)
        assert main(args, authority=authority) == 4
    registered = Store(Roots.resolve(choice), authority).identity()

    assert main(args, authority=authority) == (3 if race else 0)
    assert Store(Roots.resolve(choice), authority).identity() == registered
    assert Roots.resolve().data == (Path("/other") if race else choice)
    assert list(settings.parent.iterdir()) == [settings]


def test_init_does_not_publish_choice_when_database_creation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(store: Store, *, location: object) -> str:
        raise Problem(Reason.UNAVAILABLE, "Test refusal")

    monkeypatch.setattr(Store, "initialize", refuse)

    assert main(["init", "--data", str(tmp_path / "models")], authority=tmp_path / "a") == 3
    assert not list(Roots.resolve().config.iterdir())


@pytest.mark.parametrize("existing", [True, False])
def test_initialize_refuses_directory_swapped_during_settings_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, existing: bool
) -> None:
    authority = tmp_path / "authority"
    folder = tmp_path / "drive"
    folder.mkdir(mode=0o700)
    chosen = folder if existing else folder / "new"
    setup = launcher(None, True, authority=authority).storage_setup()
    preview = setup.preview(chosen)
    sync = os.fsync

    def swap(fd: int) -> None:
        sync(fd)
        if not (tmp_path / "old").exists():
            folder.rename(tmp_path / "old")
            folder.mkdir(mode=0o700)

    monkeypatch.setattr(os, "fsync", swap)

    with pytest.raises(Problem) as failure:
        setup.initialize(preview)

    assert failure.value.reason == Reason.CHANGED
    assert not authority.exists()
    assert not list(folder.iterdir())
    assert not (Roots.resolve().config / "settings.toml").exists()


@pytest.mark.parametrize("change", ["missing", "different", "invalid"])
def test_init_reports_uncertain_settings_when_user_file_changes_during_registration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str, capsys: pytest.CaptureFixture[str]
) -> None:
    authority = tmp_path / "authority"
    data = tmp_path / "models"
    settings = Roots.resolve().config / "settings.toml"
    settings.parent.mkdir(parents=True, mode=0o700)
    settings.write_text(f'data = "{data}"')
    sync = os.fsync

    def replace_setting(fd: int) -> None:
        sync(fd)
        if settings.exists():
            if change == "missing":
                settings.unlink()
            else:
                settings.write_text('data = "/other"' if change == "different" else "invalid")

    monkeypatch.setattr(os, "fsync", replace_setting)

    status = main(["init", "--data", str(data), "--json"], authority=authority)

    assert status == 4
    error = json.loads(capsys.readouterr().out)["error"]
    assert error["reason"] == "uncertain"
    assert "same path" in error["remedy"]
    assert (authority / "registration.json").is_file()


@pytest.mark.parametrize("replace_target", [False, True])
def test_initialize_refuses_competing_registration_during_settings_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, replace_target: bool
) -> None:
    authority = tmp_path / "authority"
    data = tmp_path / "chosen"
    data.mkdir(mode=0o700)
    competitor = Store(Roots.resolve(data), authority)
    setup = launcher(None, True, authority=authority).storage_setup()
    selection = setup.preview(data)
    sync = os.fsync
    winner: list[str] = []

    def compete(fd: int) -> None:
        sync(fd)
        monkeypatch.setattr(os, "fsync", sync)
        if replace_target:
            data.rename(tmp_path / "old")
            data.mkdir(mode=0o700)
        winner.append(competitor.initialize())

    monkeypatch.setattr(os, "fsync", compete)

    with pytest.raises(Problem) as failure:
        setup.initialize(selection)

    assert failure.value.reason == Reason.CONFLICT
    assert winner == [competitor.identity()]
    assert not (Roots.resolve().config / "settings.toml").exists()


@pytest.mark.parametrize("failure", ["publication_and_cleanup", "registration", "directory"])
def test_init_preserves_recovery_on_partial_publication_failure(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    failure: str,
) -> None:
    data = tmp_path / "drive"
    authority = tmp_path / "authority"
    store = Store(Roots.resolve(data), authority)
    sync = os.fsync

    def fail(*args: object, **kwargs: object) -> None:
        raise OSError("Read-only filesystem")

    def interrupt(fd: int) -> None:
        target = store.registration if failure == "registration" else authority
        if target.exists() and os.path.samestat(os.fstat(fd), target.stat()):
            raise OSError("Sync failed")
        sync(fd)

    with monkeypatch.context() as changes:
        if failure == "publication_and_cleanup":
            changes.setattr("llm_recipes.infrastructure.database.setup.exclusive", fail)
            changes.setattr(os, "unlink", fail)
        else:
            changes.setattr(os, "fsync", interrupt)

        status = main(["init", "--data", str(data), "--json"], authority=authority)

    assert status == 4
    error = json.loads(capsys.readouterr().out)["error"]
    assert "same path" in error["remedy"]
    original = store.identity()
    assert not (store.roots.config / "settings.toml").exists()
    assert main(["init", "--data", str(data)], authority=authority) == 0
    assert Store(Roots.resolve(), authority).identity() == original


@pytest.mark.parametrize("target", ["registration", "authority", "config"])
def test_init_remains_uncertain_while_sync_keeps_failing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    data = tmp_path / "drive"
    authority = tmp_path / "authority"
    store = Store(Roots.resolve(data), authority)
    path = {
        "registration": store.registration,
        "authority": authority,
        "config": store.roots.config,
    }[target]
    sync = os.fsync

    def fail(fd: int) -> None:
        if path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
            raise OSError("Persistent sync failure")
        sync(fd)

    args = ["init", "--data", str(data)]
    with monkeypatch.context() as changes:
        changes.setattr(os, "fsync", fail)
        assert main(args, authority=authority) == 4
        original = store.identity()

        assert main(args, authority=authority) == 4

    assert main(args, authority=authority) == 0
    assert Store(Roots.resolve(), authority).identity() == original


@pytest.mark.parametrize("target", ["registration", "authority"])
def test_init_withholds_settings_if_data_directory_changes_during_registration_sync(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, target: str
) -> None:
    data = tmp_path / "drive"
    authority = tmp_path / "authority"
    store = Store(Roots.resolve(data), authority)
    path = store.registration if target == "registration" else authority
    sync = os.fsync

    def swap(fd: int) -> None:
        sync(fd)
        if path.exists() and os.path.samestat(os.fstat(fd), path.stat()):
            data.rename(tmp_path / "original")
            data.mkdir(mode=0o700)

    monkeypatch.setattr(os, "fsync", swap)

    status = main(["init", "--data", str(data)], authority=authority)

    assert status == 4
    assert not (store.roots.config / "settings.toml").exists()
    assert store.registration.is_file()
    with pytest.raises(Problem) as changed:
        store.identity()
    assert changed.value.reason == Reason.CHANGED


def test_storage_recovery_preserves_matching_setting_when_publication_acknowledgment_is_lost(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "authority"
    data = tmp_path / "chosen"
    app = launcher(data, True, authority=authority)
    storage = app.storage_setup()
    preview = storage.preview(data)
    settings = app.store.roots.config / "settings.toml"
    sync = os.fsync

    def interrupt(fd: int) -> None:
        if settings.exists() and os.path.samestat(os.fstat(fd), settings.parent.stat()):
            raise OSError("Fixture: settings published but directory sync interrupted")
        sync(fd)

    with monkeypatch.context() as changes:
        changes.setattr(os, "fsync", interrupt)
        with pytest.raises(Problem, match="Could not confirm"):
            storage.initialize(preview)
    identity = app.store.identity()
    before = settings.stat(), settings.read_bytes()
    recovery = storage_recovery(None, authority)
    report = recovery.inspect(data)
    assert report.review is not None
    assert report.review.decisions == (StorageDecision.CONTINUE,)

    handoff = recovery.resolve(report.review, StorageDecision.CONTINUE)
    verified = recovery.verified_store(handoff, Roots.resolve(), DataOrigin.SETTINGS)

    assert verified.identity() == identity
    assert settings.stat().st_ino == before[0].st_ino
    assert settings.stat().st_mtime_ns == before[0].st_mtime_ns
    assert settings.read_bytes() == before[1]


@pytest.mark.parametrize("change", ["setting", "config-directory", "override", "data-directory"])
def test_storage_recovery_refuses_publication_when_reviewed_evidence_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    authority = tmp_path / "authority"
    data = tmp_path / "chosen"
    store = launcher(data, True, authority=authority).store
    store.initialize()
    store.roots.config.mkdir(mode=0o700, parents=True)
    settings = store.roots.config / "settings.toml"
    recovery = storage_recovery(None, authority)
    review = recovery.inspect(None).review
    assert review is not None
    assert StorageDecision.SAVE in review.decisions
    other = tmp_path / "other"
    other.mkdir()
    marker = other / "marker"
    marker.write_bytes(b"independent storage")
    before = store.registration.read_bytes(), store.path.read_bytes()
    if change == "setting":
        settings.write_text(f"data = {json.dumps(str(other))}\n")
    elif change == "config-directory":
        store.roots.config.rename(tmp_path / "old-config")
        store.roots.config.mkdir(mode=0o700)
    elif change == "override":
        monkeypatch.setenv("LLM_RECIPES_DATA", str(other))
    else:
        data.rename(tmp_path / "old-data")
        data.mkdir()

    with pytest.raises(Problem) as refusal:
        recovery.resolve(review, StorageDecision.SAVE)

    assert refusal.value.reason in (Reason.CHANGED, Reason.CONFLICT)
    assert settings.exists() == (change == "setting")
    if settings.exists():
        assert tomllib.loads(settings.read_text()) == {"data": str(other)}
    assert (store.registration.read_bytes(), store.path.read_bytes()) == before
    assert marker.read_bytes() == b"independent storage"


@pytest.mark.parametrize("via_cli", [False, True], ids=["recovery", "init"])
def test_storage_publishes_settings_under_installed_launcher_admission(
    tmp_path: Path, via_cli: bool
) -> None:
    authority = tmp_path / "authority"
    data = tmp_path / "registered"
    store = launcher(data, True, authority=authority).store
    identity = store.initialize()
    recovery = storage_recovery(None, authority)
    review = recovery.inspect(None).review
    assert review is not None
    fd = os.open(authority, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)

        if via_cli:
            assert main(["init", "--data", str(data)], authority=authority) == 0
        else:
            assert recovery.resolve(review, StorageDecision.SAVE).store == identity
    finally:
        os.close(fd)

    assert Roots.resolve().data == data
    assert store.identity() == identity


@pytest.mark.parametrize("via_cli", [False, True], ids=["recovery", "init"])
def test_storage_publication_refuses_replacement_configuration_when_directory_appears(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, via_cli: bool
) -> None:
    authority = tmp_path / "authority"
    backend = launcher(tmp_path / "registered", True, authority=authority)
    backend.store.initialize()
    config = backend.store.roots.config
    config.parent.mkdir(parents=True, mode=0o700)
    recovery = storage_recovery(None, authority)
    review = recovery.inspect(None).review
    assert review is not None
    previous = config.with_name("old-config")
    mkdir = os.mkdir

    def replace_config() -> None:
        config.rename(previous)
        mkdir(config, mode=0o700)

    def swap_after_mkdir(
        path: str | bytes | os.PathLike[str], mode: int, *, dir_fd: int | None = None
    ) -> None:
        mkdir(path, mode, dir_fd=dir_fd)
        if path in (config.name, config):
            replace_config()

    def swap_after_rename(parent: int, name: str, target: int, destination: str) -> None:
        exclusive_between(parent, name, target, destination)
        if destination == config.name:
            replace_config()

    with monkeypatch.context() as change:
        change.setattr(os, "mkdir", swap_after_mkdir)
        change.setattr(storage_setup, "exclusive_between", swap_after_rename)

        if via_cli:
            with pytest.raises(Problem) as error:
                backend.storage_setup().initialize()
        else:
            with pytest.raises(Problem) as error:
                recovery.resolve(review, StorageDecision.SAVE)

    assert error.value.reason == Reason.CHANGED
    assert not list(config.iterdir())
    assert not list(previous.iterdir())


@pytest.mark.parametrize("verification", [1, 2], ids=["before-staging", "before-publication"])
def test_storage_recovery_refuses_replacement_configuration_during_store_verification(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, verification: int
) -> None:
    authority = tmp_path / "authority"
    store = launcher(tmp_path / "registered", True, authority=authority).store
    store.initialize()
    config = store.roots.config
    config.mkdir(parents=True, mode=0o700)
    recovery = storage_recovery(None, authority)
    review = recovery.inspect(None).review
    assert review is not None
    previous = tmp_path / "old-config"
    validate = Store._require_compatible_store
    checks = 0

    def replace_config(candidate: Store, store_id: str) -> int:
        nonlocal checks
        checks += 1
        if checks == verification:
            config.rename(previous)
            config.mkdir(mode=0o700)
        return validate(candidate, store_id)

    monkeypatch.setattr(Store, "_require_compatible_store", replace_config)

    with pytest.raises(Problem) as error:
        recovery.resolve(review, StorageDecision.SAVE)

    assert error.value.reason in {Reason.CHANGED, Reason.UNCERTAIN}
    assert not list(config.iterdir())
    assert not list(previous.iterdir())


@pytest.mark.parametrize(
    ("condition", "status"),
    [
        ("legacy-1", StoreStatus.LEGACY_SCHEMA),
        ("legacy-2", StoreStatus.LEGACY_SCHEMA),
        ("newer", StoreStatus.NEWER_SCHEMA),
        ("unrelated", StoreStatus.UNRELATED_DATABASE),
        ("database-missing", StoreStatus.MISSING),
        ("mount-missing", StoreStatus.MISSING),
        ("missing-registration", StoreStatus.UNAVAILABLE),
        ("malformed-registration", StoreStatus.UNAVAILABLE),
    ],
)
def test_storage_recovery_withholds_choices_when_registration_or_store_is_unverified(
    tmp_path: Path, condition: str, status: StoreStatus
) -> None:
    authority = tmp_path / "authority"
    store = launcher(None, True, authority=authority).store
    store.initialize()
    if condition == "missing-registration":
        store.registration.unlink()
    elif condition == "malformed-registration":
        store.registration.write_bytes(b"{")
    elif condition == "database-missing":
        store.path.unlink()
    elif condition == "mount-missing":
        store.roots.data.rename(tmp_path / "offline-drive")
    else:
        pragma = {
            "legacy-1": "PRAGMA user_version=1",
            "legacy-2": "PRAGMA user_version=2",
            "newer": "PRAGMA user_version=4",
            "unrelated": "PRAGMA application_id=0",
        }[condition]
        with sqlite3.connect(store.path, autocommit=True) as db:
            db.execute(pragma)
    before = {path: path.read_bytes() for path in (store.path, store.registration) if path.exists()}

    report = storage_recovery(None, authority).inspect(None)

    assert report.review is None
    assert report.effective.storage is not None
    assert report.effective.storage.status == status
    assert {path: path.read_bytes() for path in before} == before
    assert not (store.roots.config / "settings.toml").exists()


def test_storage_recovery_leaves_hot_journal_and_database_intact(tmp_path: Path) -> None:
    authority = tmp_path / "authority"
    store = launcher(None, True, authority=authority).store
    store.initialize()
    subprocess.run(
        [
            sys.executable,
            "-c",
            """import os, sqlite3, sys
with sqlite3.connect(sys.argv[1], autocommit=True) as db:
    db.execute('CREATE TABLE fixture (value BLOB)')
    db.execute('INSERT INTO fixture VALUES (zeroblob(4096))')
    db.execute('PRAGMA cache_size=2')
    db.execute('BEGIN IMMEDIATE')
    db.execute('UPDATE fixture SET value=zeroblob(8192)')
    db.executemany('INSERT INTO fixture VALUES (zeroblob(4096))', [()] * 30)
    os._exit(0)
""",
            str(store.path),
        ],
        check=True,
        timeout=5,
    )
    journal = store.path.with_name("launcher.sqlite3-journal")
    before = tuple(path.read_bytes() for path in (store.path, journal, store.registration))

    report = storage_recovery(None, authority).inspect(None)

    assert report.review is None
    assert report.effective.storage is not None
    assert report.effective.storage.status == StoreStatus.INTERRUPTED
    assert report.effective.storage.schema is None
    assert tuple(path.read_bytes() for path in (store.path, journal, store.registration)) == before
    assert not store.roots.config.exists()


def test_storage_recovery_withholds_choices_when_registered_data_is_inaccessible(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    authority = tmp_path / "authority"
    store = launcher(None, True, authority=authority).store
    store.initialize()
    access = os.access

    def denied(path: Path | str, mode: int) -> bool:
        return path != store.roots.data and access(path, mode)

    monkeypatch.setattr(os, "access", denied)

    report = storage_recovery(None, authority).inspect(None)

    assert report.review is None
    assert "Cannot access the registered data location" in report.blocker
    assert not store.roots.config.exists()

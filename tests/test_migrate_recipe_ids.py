"""Local data migration never merges folders or changes their contents."""

import fcntl
import json
import subprocess
from pathlib import Path

import migrate_recipe_ids as migration
import pytest
from recipe_ids import LEGACY_RECIPE_IDS

OLD, NEW = next(iter(LEGACY_RECIPE_IDS.items()))


@pytest.fixture
def home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    data = tmp_path / "data"
    data.mkdir()
    monkeypatch.setenv("LLM_RECIPES_HOME", str(data))
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "prefix"))
    checkout = tmp_path / "source"
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    monkeypatch.setattr(migration, "CHECKOUT", checkout)
    monkeypatch.setattr(migration, "check_containers", lambda _paths: None)
    return data


def test_preview_prints_only_planned_moves_without_writes(
    home: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    old = home / "baselines" / OLD
    old.mkdir(parents=True)

    assert migration.main([]) == 0

    assert str(old) in capsys.readouterr().out
    assert set(home.rglob("*")) == {old, old.parent}


def test_apply_and_rollback_preserve_payloads_and_skip_unjournaled_folders(home: Path) -> None:
    old = home / "recipes" / OLD
    new = old.with_name(NEW)
    old.mkdir(parents=True)
    (old / "prepared.json").write_bytes(b"historical path: " + OLD.encode())
    inode = (old / "prepared.json").stat().st_ino
    untouched = home / "baselines" / NEW
    untouched.mkdir(parents=True)

    for mode in ("--apply", "--apply", "--rollback", "--rollback"):
        assert migration.main([mode]) == 0
        payload = (old if mode == "--rollback" else new) / "prepared.json"
        assert payload.stat().st_ino == inode
        assert payload.read_bytes() == b"historical path: " + OLD.encode()
        assert untouched.is_dir()
        assert not untouched.with_name(OLD).exists()


def test_migrate_recovers_both_moves_from_mixed_v1_journal(home: Path) -> None:
    retired = "qwen3.8-27b-gguf"
    legacy = f"{retired}-rx-9070-xt-16-gb-vram"
    moved = home / "recipes" / NEW
    pending = home / "baselines" / legacy
    moved.mkdir(parents=True)
    pending.mkdir(parents=True)
    assert migration.main(["--apply"]) == 0
    assert not (home / migration.JOURNAL).exists()
    assert pending.is_dir()
    with migration.directory_fd(home) as fd:
        migration.write_journal(
            home / migration.JOURNAL,
            {
                f"recipes/{OLD}": [moved.stat().st_dev, moved.stat().st_ino],
                f"baselines/{legacy}": [pending.stat().st_dev, pending.stat().st_ino],
            },
            fd,
        )

    assert migration.main(["--apply"]) == 0
    assert moved.is_dir()
    assert pending.with_name(retired).is_dir()
    assert migration.main(["--rollback"]) == 0
    assert moved.with_name(OLD).is_dir()
    assert pending.is_dir()


@pytest.mark.parametrize("blocker", ["collision", "symlink", "selection", "docker"])
def test_apply_refuses_entire_plan_on_blocker(
    home: Path, monkeypatch: pytest.MonkeyPatch, blocker: str
) -> None:
    first = home / "recipes" / OLD
    last = home / "baselines" / OLD
    first.mkdir(parents=True)
    last.mkdir(parents=True)
    if blocker == "collision":
        last.with_name(NEW).mkdir()
    elif blocker == "symlink":
        last.with_name(NEW).symlink_to(home / "absent")
    elif blocker == "selection":
        selection = home.parent / "prefix/selections" / f"{NEW}.json"
        selection.parent.mkdir(parents=True)
        selection.write_text(json.dumps(["/a/dangling/trial"]))
    else:

        def unknown(_paths: list[Path]) -> None:
            raise RuntimeError("Docker unavailable")

        monkeypatch.setattr(migration, "check_containers", unknown)

    assert migration.main(["--apply"]) == 1

    assert first.is_dir()
    assert last.is_dir()
    assert not (home / migration.JOURNAL).exists()


@pytest.mark.parametrize("mode", ["--apply", "--rollback"])
def test_resume_reconciles_moved_inodes_after_interruption(
    home: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    for group in ("recipes", "baselines"):
        (home / group / OLD).mkdir(parents=True)
    rename = migration.rename_directory

    def interrupt(source: Path, target: Path) -> None:
        rename(source, target)
        raise OSError("power loss")

    with monkeypatch.context() as patch:
        patch.setattr(migration, "rename_directory", interrupt)
        assert migration.main(["--apply"]) == 1

    assert migration.main([mode]) == 0
    for group in ("recipes", "baselines"):
        assert (home / group / (NEW if mode == "--apply" else OLD)).is_dir()


def test_rollback_ignores_legacy_directories_not_in_journal(home: Path) -> None:
    original = home / "recipes" / OLD
    original.mkdir(parents=True)
    assert migration.main(["--apply"]) == 0
    unrelated = home / "baselines" / OLD
    unrelated.mkdir(parents=True)

    assert migration.main(["--rollback"]) == 0

    assert original.is_dir()
    assert unrelated.is_dir()
    assert not unrelated.with_name(NEW).exists()


def test_rollback_refuses_replacement_directory(home: Path) -> None:
    old = home / "recipes" / OLD
    old.mkdir(parents=True)
    assert migration.main(["--apply"]) == 0
    new = old.with_name(NEW)
    new.rename(new.with_name("backup"))
    new.mkdir()

    assert migration.main(["--rollback"]) == 1

    assert new.is_dir()
    assert not old.exists()


@pytest.mark.parametrize("path", ["relative", "checkout", "redirect", "prepare-lock"])
def test_apply_refuses_unsafe_root_or_preparation_in_progress(
    home: Path, monkeypatch: pytest.MonkeyPatch, path: str
) -> None:
    old = home / "recipes" / OLD
    old.mkdir(parents=True)
    with (old / ".prepare.lock").open("w") as lock:
        if path == "relative":
            monkeypatch.setenv("LLM_RECIPES_HOME", "data")
        elif path == "checkout":
            (home / ".git").mkdir()
        elif path == "redirect":
            link = home.with_name("redirect")
            link.symlink_to(home, target_is_directory=True)
            monkeypatch.setenv("LLM_RECIPES_HOME", str(link))
        else:
            fcntl.flock(lock, fcntl.LOCK_EX)

        assert migration.main(["--apply"]) == 1

    assert old.is_dir()


@pytest.mark.parametrize(("recipe", "mounts"), [(OLD, "[]"), ("", "bind"), ("", "not json")])
def test_check_containers_refuses_active_recipe_mount_or_unknown_state(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, recipe: str, mounts: str
) -> None:
    if mounts == "bind":
        mounts = json.dumps([{"Type": "bind", "Source": str(tmp_path)}])

    def docker(command: str, *args: str) -> str:
        return f"0123456789ab|{recipe}\n" if command == "ps" else mounts

    monkeypatch.setattr(migration, "docker", docker)

    with pytest.raises(ValueError, match=r"container|mount listing"):
        migration.check_containers([tmp_path / "recipes" / OLD])


def test_apply_refuses_live_trial_checkout_for_same_data_home(
    home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    old = home / "recipes" / OLD
    old.mkdir(parents=True)
    checkout = home.parent / "checkout"
    checkout.mkdir()
    subprocess.run(["git", "init", "-q", str(checkout)], check=True)
    monkeypatch.setattr(migration, "CHECKOUT", checkout)
    trial = checkout / ".git/strata-trials/candidate.json"
    trial.parent.mkdir()
    candidate = home.parent / "trial"
    candidate.mkdir()
    trial.write_text(json.dumps({"candidate": str(candidate), "models": str(home)}))

    assert migration.main(["--apply"]) == 1

    assert old.is_dir()
    assert trial.is_file()

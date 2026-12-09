import json
import os
import subprocess
from collections.abc import Iterator
from pathlib import Path
from unittest.mock import Mock

import pytest
import removal_execution
import removal_journal
from docker_endpoint import DockerEngine
from install import build_snapshot
from launch import main
from removal_journal import removal_operations
from test_removal_execution import _consumer_link, _donor, _roots

_PAYLOAD = b"payload"


@pytest.fixture(autouse=True)
def private_umask() -> Iterator[None]:
    previous = os.umask(0o077)
    try:
        yield
    finally:
        os.umask(previous)


@pytest.fixture
def scope(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, Path, Path]:
    """Fixture roots whose checkout is a real Git clone, so trial registries are real."""
    prefix, checkout, models = _roots(tmp_path)
    _donor(models)
    subprocess.run(
        ["git", "-c", "init.defaultBranch=main", "init", "-q", str(checkout)], check=True
    )
    registry = checkout / ".git"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(tmp_path / "unused-gitconfig"))
    monkeypatch.setattr("launch.ROOT", checkout)
    monkeypatch.setattr("removal_safety.inspect_recorded_bindings", lambda *_a, **_k: ())
    monkeypatch.setattr(
        "removal_safety.DockerEngine.current",
        classmethod(lambda cls, **_kwargs: Mock(spec=DockerEngine)),
    )
    return prefix, checkout, models, registry, tmp_path


def _registry_arguments(registry: Path) -> list[str]:
    return ["--trial-registry", str(registry)]


def test_remove_requires_an_explicit_scope_decision(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["remove", "alpha", "--models", str(tmp_path)])

    assert stopped.value.code == 2


def test_remove_rejects_preview_and_confirmation_together(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["remove", "alpha", "--models", str(tmp_path), "--dry-run", "--yes"])

    assert stopped.value.code == 2


def test_user_data_confirmation_requires_deletion(tmp_path: Path) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(
            [
                "remove",
                "alpha",
                "--models",
                str(tmp_path),
                "--dry-run",
                "--yes-user-data",
            ]
        )

    assert stopped.value.code == 2


def test_remove_dry_run_reports_consulted_trial_registries(
    scope: tuple[Path, Path, Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _prefix, _checkout, models, registry, _tmp = scope

    status = main(
        [
            "remove",
            "alpha",
            "--models",
            str(models),
            "--dry-run",
            "--json",
            *_registry_arguments(registry),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert Path(result["trial_registries"][0]) == registry.resolve()
    assert [item["path"] for item in result["artifacts"]] == [str(models / "recipes/alpha")]


def test_remove_reports_source_trial_registry_when_running_from_installed_snapshot(
    scope: tuple[Path, Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix, checkout, models, registry, _tmp = scope
    snapshot = prefix / "app"
    build_snapshot(checkout, snapshot)
    monkeypatch.setattr("launch.ROOT", snapshot)

    status = main(["remove", "alpha", "--models", str(models), "--dry-run", "--json"])

    assert status == 0
    result = json.loads(capsys.readouterr().out)
    assert result["trial_registries"] == [str(registry.resolve())]


def test_remove_refuses_to_ignore_missing_source_registry_in_installed_snapshot(
    scope: tuple[Path, Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix, checkout, models, registry, _tmp = scope
    snapshot = prefix / "app"
    build_snapshot(checkout, snapshot)
    monkeypatch.setattr("launch.ROOT", snapshot)
    registry.rename(checkout / "moved-registry")

    with pytest.raises(SystemExit) as stopped:
        main(["remove", "alpha", "--models", str(models), "--dry-run"])

    assert stopped.value.code == 2
    assert str(registry) in capsys.readouterr().err


def test_remove_pins_every_supplied_trial_registry(
    scope: tuple[Path, Path, Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _prefix, _checkout, models, registry, tmp = scope
    other = tmp / "other-clone"
    other.mkdir()
    subprocess.run(["git", "-c", "init.defaultBranch=main", "init", "-q", str(other)], check=True)

    status = main(
        [
            "remove",
            "alpha",
            "--models",
            str(models),
            "--dry-run",
            "--json",
            *_registry_arguments(registry),
            *_registry_arguments(other),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert [Path(path) for path in result["trial_registries"]] == [
        registry.resolve(),
        (other / ".git").resolve(),
    ]


def test_remove_refuses_an_unavailable_trial_registry(
    scope: tuple[Path, Path, Path, Path, Path], tmp_path: Path
) -> None:
    _prefix, _checkout, models, _registry, _tmp = scope

    with pytest.raises(SystemExit) as stopped:
        main(
            [
                "remove",
                "alpha",
                "--models",
                str(models),
                "--dry-run",
                "--trial-registry",
                str(tmp_path / "missing-common"),
            ]
        )

    assert stopped.value.code == 2


def test_remove_yes_deletes_recipe_scope_and_materializes_retained_consumer(
    scope: tuple[Path, Path, Path, Path, Path],
) -> None:
    prefix, _checkout, models, registry, _tmp = scope
    donor = models / "recipes/alpha/donor.safetensors"
    link = _consumer_link(models, donor)

    status = main(
        [
            "remove",
            "alpha",
            "--models",
            str(models),
            "--yes",
            "--allow-copy",
            *_registry_arguments(registry),
        ]
    )

    assert status == 0
    assert not (models / "recipes/alpha").exists()
    assert not link.is_symlink()
    assert link.read_bytes() == _PAYLOAD
    assert removal_operations(prefix) == ()
    assert not list((prefix / "operations/removal").iterdir())


def test_remove_yes_json_reports_the_outcome(
    scope: tuple[Path, Path, Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    prefix, _checkout, models, registry, _tmp = scope

    status = main(
        [
            "remove",
            "alpha",
            "--models",
            str(models),
            "--yes",
            "--json",
            *_registry_arguments(registry),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert result["state"] == "removed"
    assert result["recipe"] == "alpha"
    assert result["error"] is None
    assert Path(result["trial_registries"][0]) == registry.resolve()
    assert Path(result["deleted"][0]) == models / "recipes/alpha"
    assert len(result["operation"]) == 32
    assert not (models / "recipes/alpha").exists()
    assert removal_operations(prefix) == ()


def test_clean_yes_deletes_only_selected_categories(
    scope: tuple[Path, Path, Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    prefix, _checkout, models, registry, _tmp = scope
    baseline = models / "baselines/alpha"
    baseline.mkdir(parents=True)
    retained = models / "recipes/beta/model.gguf"
    retained.parent.mkdir(parents=True, exist_ok=True)
    retained.symlink_to(models / "recipes/alpha/donor.safetensors")

    status = main(
        [
            "clean",
            "alpha",
            "--models",
            str(models),
            "--artifacts",
            "baselines",
            "--yes",
            "--json",
            *_registry_arguments(registry),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert result["state"] == "cleaned"
    assert result["categories"] == ["baselines"]
    assert result["excluded"] == [str(models / "recipes/alpha")]
    assert result["deleted"] == [str(baseline)]
    assert not baseline.exists()
    assert (models / "recipes/alpha/donor.safetensors").is_file()
    assert retained.is_symlink()
    assert not list((prefix / "operations/removal").iterdir())


def test_remove_refuses_user_data_without_its_own_confirmation(
    scope: tuple[Path, Path, Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    prefix, _checkout, models, registry, _tmp = scope
    user_data = models / "recipes/alpha/user"
    user_data.mkdir(parents=True)
    (user_data / "workflow.json").write_text("{}", encoding="utf-8")

    with pytest.raises(SystemExit) as stopped:
        main(
            [
                "remove",
                "alpha",
                "--models",
                str(models),
                "--yes",
                *_registry_arguments(registry),
            ]
        )

    captured = capsys.readouterr()
    assert stopped.value.code == 2
    assert "--yes-user-data" in captured.err
    assert user_data.is_dir()
    assert removal_operations(prefix) == ()


@pytest.mark.parametrize("machine_readable", [False, True])
def test_remove_reports_failure_without_recovery_when_entry_pinning_fails(
    scope: tuple[Path, Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    machine_readable: bool,
) -> None:
    prefix, _checkout, models, _registry, _tmp = scope
    detail = "Removal entry changed before journaling"
    pin_failed = Mock(side_effect=ValueError(detail))
    monkeypatch.setattr(removal_execution, "pin_removal_entry", pin_failed)
    options = ["--json"] if machine_readable else []

    status = main(["remove", "alpha", "--models", str(models), "--yes", *options])

    assert status == 1
    assert removal_operations(prefix) == ()
    captured = capsys.readouterr()
    if machine_readable:
        result = json.loads(captured.out)
        assert result["state"] == "failed"
        assert "operation" not in result
        assert result["error"] == detail
    else:
        assert detail in captured.err
        assert "recovery" not in captured.err
        assert "reconcile" not in captured.err


def test_remove_yes_reports_recovery_with_the_operation_id(
    scope: tuple[Path, Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix, _checkout, models, registry, _tmp = scope
    monkeypatch.setattr(
        removal_execution, "_final_check", Mock(side_effect=ValueError("verification stopped"))
    )

    status = main(
        [
            "remove",
            "alpha",
            "--models",
            str(models),
            "--yes",
            "--json",
            *_registry_arguments(registry),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert status == 1
    assert result["state"] == "needs-recovery"
    assert "verification stopped" in result["error"]
    (operation,) = removal_operations(prefix)
    assert result["operation"] == operation
    assert removal_journal.removal_journal_state(prefix, operation) == "active"


def test_recover_removal_converges_an_interrupted_journal(
    scope: tuple[Path, Path, Path, Path, Path],
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix, _checkout, models, registry, _tmp = scope
    verified = removal_execution._final_check
    monkeypatch.setattr(
        removal_execution, "_final_check", Mock(side_effect=ValueError("verification stopped"))
    )
    failed = main(
        [
            "remove",
            "alpha",
            "--models",
            str(models),
            "--yes",
            "--json",
            *_registry_arguments(registry),
        ]
    )
    (operation,) = removal_operations(prefix)
    capsys.readouterr()
    monkeypatch.setattr(removal_execution, "_final_check", verified)

    status = main(
        [
            "recover",
            operation,
            "--removal",
            "--models",
            str(models),
            "--json",
            *_registry_arguments(registry),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert failed == 1
    assert status == 0
    assert result["action"] == "recover-removal"
    assert result["state"] == "recovered"
    assert Path(result["trial_registries"][0]) == registry.resolve()
    assert not (models / "recipes/alpha").exists()
    assert removal_operations(prefix) == ()


def test_recover_removal_requires_a_data_root(scope: tuple[Path, Path, Path, Path, Path]) -> None:
    with pytest.raises(SystemExit) as stopped:
        main(["recover", "a" * 32, "--removal", "--json"])

    assert stopped.value.code == 2


def test_recover_removal_treats_an_absent_journal_as_reconciled(
    scope: tuple[Path, Path, Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    _prefix, _checkout, models, registry, _tmp = scope

    status = main(
        [
            "recover",
            "a" * 32,
            "--removal",
            "--models",
            str(models),
            "--json",
            *_registry_arguments(registry),
        ]
    )

    result = json.loads(capsys.readouterr().out)
    assert status == 0
    assert result["state"] == "complete"
    assert result["deleted"] == []
    assert result["error"] is None

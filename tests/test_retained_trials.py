import json
import shutil
import subprocess
from pathlib import Path

import pytest
from retained_selections import capture_retained_trials

_RUNTIME = "exllamav3-tabbyapi"


def _git(directory: Path, *command: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.email=test@example.test",
            "-c",
            "user.name=Test",
            "-c",
            "core.hooksPath=/dev/null",
            "-C",
            str(directory),
            *command,
        ],
        check=True,
        capture_output=True,
        timeout=10,
    )


def _trial(root: Path, models: Path, runtime: str = _RUNTIME) -> tuple[Path, Path, Path]:
    release = f"{runtime}/releases/v1"
    checkout = root / "checkout"
    checkout.mkdir()
    _git(checkout, "init", "-q")
    _git(checkout, "commit", "-q", "--allow-empty", "-m", "initial")
    candidate = root / "candidate"
    _git(checkout, "worktree", "add", "-q", "-b", f"{runtime}-v1", str(candidate))
    lock = {"target": {"revision": "a" * 40}}
    files = {
        "recipes/beta/config/launch.json": {"runtime": release, "port": 5000},
        f"runtimes/{release}/runtime.json": {"adapter": "tabbyapi"},
        f"runtimes/{release}/container/versions.lock.json": {"test": "build"},
    }
    for name, contents in files.items():
        path = candidate / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(contents))
    (candidate / "recipes/beta/config/models.lock.json").write_text(json.dumps(lock))
    common = checkout / ".git"
    record = common / f"{runtime}-trials/v1.json"
    record.parent.mkdir()
    record.write_text(
        json.dumps(
            {
                "models": str(models),
                "candidate": str(candidate),
                "files": files,
                "model_locks": {"beta": lock},
            }
        )
    )
    return common, candidate, record


def test_capture_retained_trials_pins_registered_candidate_and_inputs(tmp_path: Path) -> None:
    models = tmp_path / "models"
    common, candidate, record = _trial(tmp_path, models)
    models.mkdir()

    (trial,) = capture_retained_trials(common, models)

    assert trial.runtime == _RUNTIME
    assert trial.release == "v1"
    assert trial.checkout == candidate
    assert trial.recipes == ("beta",)
    assert {pin.path for pin in trial.inputs} >= {
        str(candidate / "recipes/beta/config/models.lock.json"),
        str(record),
    }


@pytest.mark.parametrize("drift", ["branch", "stale registration", "generated file", "model lock"])
def test_capture_retained_trials_refuses_unproven_candidate(tmp_path: Path, drift: str) -> None:
    models = tmp_path / "models"
    common, candidate, _ = _trial(tmp_path, models)
    models.mkdir()
    if drift == "branch":
        _git(candidate, "switch", "-q", "--detach")
    elif drift == "stale registration":
        _git(common.parent, "worktree", "lock", str(candidate))
        moved = candidate.with_name("moved")
        candidate.rename(moved)
        shutil.copytree(moved, candidate, ignore=shutil.ignore_patterns(".git"))
        _git(candidate, "init", "-q")
    elif drift == "generated file":
        (candidate / "recipes/beta/config/launch.json").write_text("{}")
    else:
        (candidate / "recipes/beta/config/models.lock.json").write_text("{}")

    with pytest.raises(ValueError, match="Retained trial"):
        capture_retained_trials(common, models)


def test_capture_retained_trials_accepts_resumed_strata_without_old_model_snapshots(
    tmp_path: Path,
) -> None:
    models = tmp_path / "models"
    common, candidate, record = _trial(tmp_path, models, runtime="strata")
    state = json.loads(record.read_text())
    state["model_locks"] = {}
    record.write_text(json.dumps(state))

    (trial,) = capture_retained_trials(common, models)

    assert trial.runtime == "strata"
    assert str(candidate / "recipes/beta/config/models.lock.json") in {
        pin.path for pin in trial.inputs
    }


def test_capture_retained_trials_skips_disjoint_data_root(tmp_path: Path) -> None:
    common, _, _ = _trial(tmp_path, tmp_path / "other-models")

    assert capture_retained_trials(common, tmp_path / "models") == ()

import json
import os
import shlex
import subprocess
from pathlib import Path
from typing import Any
from unittest.mock import Mock

import pytest
import upgrade_strata as upgrade
from docker_endpoint import DockerEngine
from launcher import local_selections
from paths import data_home, runtime_prefix

_BASE_IMAGE = "sha256:" + "a" * 64
_TRIAL_IMAGE = "sha256:" + "b" * 64


def _record_smoke(key: str) -> None:
    record = upgrade.trial_record(key)
    state = json.loads(record.read_text())
    state["image_id"] = _TRIAL_IMAGE
    state["model_smoke"] = {
        "image_id": _TRIAL_IMAGE,
        "recipes": dict.fromkeys(upgrade.trial_names(state["files"]), "b" * 64),
    }
    upgrade.save(record, state)


def _verified(*_args: object) -> None:
    pass


@pytest.mark.parametrize(
    "remote",
    [
        "https://fixture-user@github.com/example/recipes.git",
        "ssh://git@github.com/example/recipes.git",
        "git@github.com:example/recipes.git",
    ],
)
def test_pull_request_url_uses_uncredentialed_web_url_for_github_remotes(remote: str) -> None:
    assert upgrade.github_pull_request_url(remote, "strata-v0.2.23") == (
        "https://github.com/example/recipes/pull/new/strata-v0.2.23"
    )


def test_pull_request_url_omits_link_for_other_hosts() -> None:
    remote = "https://example.invalid/owner/repo.git"
    assert upgrade.github_pull_request_url(remote, "trial") is None


def test_candidate_reuses_worktree_and_preserves_local_edits(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(root),
            "-c",
            "user.email=a@b",
            "-c",
            "user.name=T",
            "commit",
            "--allow-empty",
            "-qm",
            "initial",
        ],
        check=True,
    )
    candidate = upgrade.worktree(root, "v1.2.3")
    (candidate / "notes").write_text("keep")

    assert upgrade.worktree(root, "v1.2.3") == candidate
    assert (candidate / "notes").read_text() == "keep"
    assert not (root / "notes").exists()


def test_release_preflight_reports_missing_prepare_tool() -> None:
    with pytest.raises(ValueError, match=r"mtp_fetch\.py"):
        upgrade.inspect_source({}, {})


@pytest.mark.parametrize("conflict", [False, True])
def test_existing_image_is_checked_by_id_only_when_lock_matches(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, conflict: bool
) -> None:
    image = "llm-recipes/strata-rdna4:v1.2.3"
    digest = "sha256:" + "f" * 64
    query = Mock(side_effect=[digest, json.dumps({"pin": "other" if conflict else "expected"})])
    run = Mock()
    monkeypatch.setattr(upgrade, "output", query)
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(upgrade, "gpu_groups", list)

    if conflict:
        with pytest.raises(ValueError, match="image_suffix"):
            upgrade.build_or_check(tmp_path, image, {"pin": "expected"}, 4)
        run.assert_not_called()
    else:
        upgrade.build_or_check(tmp_path, image, {"pin": "expected"}, 4)
        run.assert_called_once()
        assert run.call_args.args == (
            [
                "sudo",
                "docker",
                "run",
                "--rm",
                "--pull=never",
                "--device=/dev/kfd",
                "--device=/dev/dri",
                digest,
            ],
        )


def test_candidate_resumes_generated_inputs_after_reference_update(tmp_path: Path) -> None:
    root = tmp_path / "repo"
    subprocess.run(["git", "init", "-q", "-b", "main", str(root)], check=True)
    commit = ["git", "-c", "user.email=a@b", "-c", "user.name=T", "commit", "-qm"]
    for path in (upgrade.LOCK, upgrade.DESCRIPTOR):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text("{}")
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run([*commit, "reference"], cwd=root, check=True)
    candidate = upgrade.worktree(root, "v1.2.3")
    for path in (upgrade.LOCK, upgrade.DESCRIPTOR):
        (candidate / path).write_text('{"candidate":true}')
    (root / "guide.md").write_text("updated")
    subprocess.run(["git", "add", "guide.md"], cwd=root, check=True)
    subprocess.run([*commit, "guide update"], cwd=root, check=True)

    assert upgrade.worktree(root, "v1.2.3") == candidate
    assert (candidate / "guide.md").read_text() == "updated"
    assert (candidate / upgrade.LOCK).read_text() == '{"candidate":true}'
    assert (candidate / upgrade.DESCRIPTOR).read_text() == '{"candidate":true}'


@pytest.fixture
def trial_reference(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    import shutil

    source = upgrade.ROOT
    root = tmp_path / "reference"
    prefix = tmp_path / "install"
    app = prefix / "app"
    models = tmp_path / "models"
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    monkeypatch.setenv("LLM_RECIPES_HOME", str(models))
    monkeypatch.setattr(upgrade, "ROOT", root)
    shutil.copytree(source / upgrade.RUNTIME, root / upgrade.RUNTIME)
    template = next((source / "recipes").glob("*flash-next*")) / "config"
    weights = {"files": [{"path": "shard.gguf", "size_bytes": 1}], "mtp": {}}
    installed_names = ("first-model", "second-model")
    for name in (*installed_names, "catalog-only"):
        config = root / "recipes" / name / "config"
        shutil.copytree(template, config)
        manifest = json.loads((config / "launch.json").read_text())
        manifest["runtime"] = "strata"
        upgrade.save(config / "launch.json", manifest)
        upgrade.save(config / "models.lock.json", {**weights, "model_id": f"{name}-source"})
        if name in installed_names:
            shard = models / "models" / f"{name}-source" / "shard.gguf"
            shard.parent.mkdir(parents=True)
            shard.write_bytes(b"x")
    shutil.rmtree(root / upgrade.RUNTIME / "releases", ignore_errors=True)
    shutil.copytree(root, app)
    upgrade.save(
        app / "VERSION",
        {"version": "2", "runtime_selection": 1, "trial_registry": str(root / ".git")},
    )
    subprocess.run(["git", "init", "-qb", "main"], cwd=root, check=True)
    for key, value in (("user.email", "test@example.org"), ("user.name", "Test")):
        subprocess.run(["git", "config", key, value], cwd=root, check=True)
    subprocess.run(["git", "add", "."], cwd=root, check=True)
    subprocess.run(["git", "commit", "-qm", "fixture"], cwd=root, check=True)
    monkeypatch.setattr(upgrade, "release", lambda *args: ("f" * 40, "e" * 64, "0.1.64"))
    monkeypatch.setattr(upgrade, "base_image", lambda tag: "rocm/dev@sha256:" + "a" * 64)
    return root


def test_adoption_refuses_to_replace_a_tampered_predecessor(
    trial_reference: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    options = upgrade.settings(trial_reference / upgrade.RUNTIME / "upgrade.json")
    monkeypatch.setattr(upgrade, "check_ready_recipe", lambda *_: None)
    monkeypatch.setattr(upgrade, "_image_id", lambda *_: _BASE_IMAGE)
    first, second = "v0.2.18", "v0.2.19"
    upgrade.upgrade(first, options, prepare_only=True)
    _record_smoke(first)
    upgrade.manage(first, delete=False, verify_adoption=_verified)
    upgrade.upgrade(second, options, prepare_only=True)
    _record_smoke(second)
    first_checkout = Path(local_selections("second-model")[-1])
    lock = first_checkout / upgrade.RUNTIME / "releases" / first / "container/versions.lock.json"
    lock.write_text("{}")
    receipts = {
        path: path.read_bytes() for path in (runtime_prefix() / "selections").glob("*.json")
    }

    with pytest.raises(ValueError, match="verified runtime inputs changed"):
        upgrade.manage(second, delete=False, verify_adoption=_verified)

    assert {path: path.read_bytes() for path in receipts} == receipts


def test_adoption_refuses_to_publish_while_data_root_is_excluded(
    trial_reference: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lifecycle_locks import data_guard

    key = "v0.2.18"
    options = upgrade.settings(trial_reference / upgrade.RUNTIME / "upgrade.json")
    monkeypatch.setattr(upgrade, "check_ready_recipe", lambda *_: None)
    upgrade.upgrade(key, options, prepare_only=True)

    with (
        data_guard(data_home(), exclusive=True),
        pytest.raises(ValueError, match="Operation is busy"),
    ):
        upgrade.manage(key, delete=False, verify_adoption=_verified)

    assert not local_selections("first-model")
    assert "previous" not in json.loads(upgrade.trial_record(key).read_text())


def test_adoption_selects_installed_strata_models_and_delete_restores_each(
    trial_reference: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from doctor import _strata_required_files
    from launcher import discover_recipes
    from test_docker_bindings import FakeMountObserver

    root = trial_reference
    models = data_home()
    app = runtime_prefix() / "app"
    installed_names = ("first-model", "second-model")
    shard = models / "models/second-model-source/shard.gguf"
    tag = "v0.2.18"
    options = upgrade.settings(root / upgrade.RUNTIME / "upgrade.json")
    shard.write_bytes(b"")
    with pytest.raises(ValueError, match="Incomplete local preparation for second-model"):
        upgrade.upgrade(tag, options, False)
    shard.write_bytes(b"x")
    query = upgrade.output
    probe = Mock(return_value=_TRIAL_IMAGE)
    run = subprocess.run
    prepared_recipes: list[str] = []

    def prepare_or_run(command: list[str], **kwargs: Any) -> subprocess.CompletedProcess[Any]:
        if command[1] == "runtimes/strata/scripts/prepare_models.py":
            prepared_recipes.append(command[3])
            return subprocess.CompletedProcess(command, 0)
        return run(command, **kwargs)

    with monkeypatch.context() as staging:
        staging.setattr(upgrade, "build_or_check", probe)
        staging.setattr(
            upgrade,
            "output",
            lambda *args, **kw: _TRIAL_IMAGE if args[0] == "sudo" else query(*args, **kw),
        )
        staging.setattr(subprocess, "run", prepare_or_run)
        upgrade.upgrade(tag, options, False)
    probe.assert_called_once()
    _record_smoke(tag)
    assert prepared_recipes == ["recipes/first-model", "recipes/second-model"]
    summary = capsys.readouterr().out.split("Strata v0.2.18 preparation complete\n")[1]
    for index, name in enumerate(installed_names, 1):
        section = summary.split(f"[{index}/2] {name}\n")[1].split("\n[")[0].splitlines()
        commands = [shlex.split(line) for line in section if line.startswith("python3 ")]
        assert commands == [
            ["python3", "scripts/launch.py", "start", name],
            ["python3", "scripts/run_baseline.py", "run", name],
        ]
    candidate = root.parent / "reference-strata-v0.2.18"
    assert ["cd", str(candidate)] in [
        shlex.split(line) for line in summary.splitlines() if line.startswith("cd ")
    ]
    old = discover_recipes(app / "recipes")
    trials = discover_recipes(candidate / "recipes")
    trial = trials[installed_names[0]]
    data_dir = models / trials[installed_names[-1]].data_subpath
    for name in installed_names:
        weights = json.loads((root / "recipes" / name / "config/models.lock.json").read_text())
        folder = models / trials[name].data_subpath
        for directory, recipe in (
            (folder / "prepared/base", old[name]),
            (folder / "prepared" / tag, trials[name]),
        ):
            versions = json.loads(
                (recipe.runtime_directory / "container/versions.lock.json").read_text()
            )
            upgrade.save(directory / "prepared.json", {"models": weights, "image": versions})
            for filename in _strata_required_files(True, Path("packs/iq3_xxs")):
                path = directory / filename
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(b"x")

    query = upgrade.output

    retagged = False

    def fake_output(*args: str, cwd: Path | None = None) -> str:
        if args[:3] == ("sudo", "docker", "run"):
            recipe = trial if _TRIAL_IMAGE in args else old[installed_names[0]]
            return (recipe.runtime_directory / "container/versions.lock.json").read_text()
        if args[:4] == ("sudo", "docker", "image", "inspect"):
            if args[-1] in (trial.image, _TRIAL_IMAGE):
                return _TRIAL_IMAGE
            return "sha256:" + "c" * 64 if retagged and args[-1] != _BASE_IMAGE else _BASE_IMAGE
        if args[:4] == ("sudo", "docker", "image", "ls"):
            return _TRIAL_IMAGE if "--all" in args else ""
        if args[:2] == ("sudo", "docker"):
            return ""
        return query(*args, cwd=cwd)

    monkeypatch.setattr(upgrade, "output", fake_output)
    mounted = False

    def docker(*args: str) -> str:
        identity = "a" * 64
        if args[:3] == ("container", "ls", "--all"):
            return identity if mounted else ""
        if args != ("container", "inspect", identity):
            return fake_output("sudo", "docker", *args)
        return json.dumps(
            [
                {
                    "Id": identity,
                    "State": {"Status": "exited"},
                    "Mounts": [
                        {
                            "Type": "bind",
                            "Source": str(data_dir),
                            "Destination": "/data",
                            "RW": False,
                        }
                    ],
                }
            ]
        )

    monkeypatch.setattr(DockerEngine, "current", lambda **_: FakeMountObserver(docker))
    run(
        ["git", "-C", str(root), "remote", "add", "origin", "git@github.com:example/recipes.git"],
        check=True,
    )
    capsys.readouterr()
    upgrade.manage(tag, False, verify_adoption=_verified)
    actions = capsys.readouterr().out
    branch = f"strata-{tag}"
    assert f"https://github.com/example/recipes/pull/new/{branch}" in actions
    assert f"git -C {candidate} push -u origin {branch}" in actions
    assert f"git -C {root} pull --ff-only" in actions
    assert f"python3 {root}/scripts/install.py install" in actions
    assert f"git -C {root} worktree remove {candidate}" in actions
    assert f"git -C {root} branch -d {branch}" in actions
    assert "promoted <release> from <worktree> to the installed snapshot" in actions
    assert "Keep the image and prepared model files" in actions
    assert actions.index("pull --ff-only") < actions.index("worktree remove")
    revision = query("git", "rev-parse", "HEAD", cwd=candidate)
    upgrade.manage(tag, False, verify_adoption=_verified)
    assert query("git", "rev-parse", "HEAD", cwd=candidate) == revision
    assert query("git", "status", "--porcelain", cwd=candidate) == ""
    selected = discover_recipes(app / "recipes")
    for name in installed_names:
        assert selected[name].directory == old[name].directory
        assert selected[name].runtime_directory == trials[name].runtime_directory
        assert selected[name].image == _TRIAL_IMAGE
    assert selected["catalog-only"] == old["catalog-only"]
    assert not (models / "recipes/catalog-only").exists()

    (candidate / "notes").write_text("keep")
    with pytest.raises(ValueError, match="pending edits"):
        upgrade.manage(tag, True)
    (candidate / "notes").unlink()
    (data_dir / "prepared/base/prepared.json").rename(data_dir / "backup")
    with pytest.raises(ValueError, match=r"prepared.json"):
        upgrade.manage(tag, True)
    assert discover_recipes(app / "recipes") == selected
    (data_dir / "backup").rename(data_dir / "prepared/base/prepared.json")
    mounted = True
    with pytest.raises(ValueError, match="A container still mounts"):
        upgrade.manage(tag, True)
    assert discover_recipes(app / "recipes") == selected
    assert candidate.is_dir()
    assert (data_dir / "prepared/base/prepared.json").is_file()

    mounted = False
    first_model, second_model = installed_names
    upgrade.manage(tag, True, recipe_name=first_model)
    retained = discover_recipes(app / "recipes")
    restored = retained[first_model]
    assert restored.image == _BASE_IMAGE
    assert restored.runtime_directory == old[first_model].runtime_directory
    assert restored.selection is not None
    assert restored.selection.active == restored.selection.baseline
    assert retained[second_model] == selected[second_model]
    assert candidate.is_dir()
    assert (data_dir / "prepared" / tag).exists()
    with pytest.raises(ValueError, match="Use the runtime family"):
        upgrade.manage(tag, True, recipe_name=first_model)
    upgrade.manage(tag, True)
    upgrade.manage(tag, True)
    retagged = True
    assert fake_output("sudo", "docker", "image", "inspect", old[first_model].image) != _BASE_IMAGE

    restored_recipes = discover_recipes(app / "recipes")

    for name in installed_names:
        assert restored_recipes[name].image == _BASE_IMAGE
        assert restored_recipes[name].runtime_directory == old[name].runtime_directory
    assert restored_recipes["catalog-only"] == old["catalog-only"]
    assert shard.read_bytes() == b"x"
    assert (data_dir / "prepared/base/prepared.json").is_file()
    assert not (data_dir / "prepared" / tag).exists()
    assert not candidate.exists()
    assert query("git", "rev-parse", f"strata-{tag}") == revision


def test_rollback_refuses_daemon_drift_before_removing_the_trial(
    trial_reference: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "v0.2.18"
    options = upgrade.settings(trial_reference / upgrade.RUNTIME / "upgrade.json")
    upgrade.upgrade(key, options, prepare_only=True)
    record = upgrade.trial_record(key)
    candidate = Path(json.loads(record.read_text())["candidate"])
    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.identity.side_effect = ["first"] * 5 + ["different"]
    engine.resolve_mount_source.side_effect = lambda path: path.resolve(strict=True)
    engine.observe.return_value = ""
    pin = Mock(return_value=engine)
    monkeypatch.setattr(DockerEngine, "current", pin)

    with pytest.raises(ValueError, match="daemon or trial image changed"):
        upgrade.manage(key, delete=True)

    assert record.is_file()
    assert candidate.is_dir()
    pin.assert_called_once()
    engine.argv.assert_not_called()


def test_rollback_preserves_trial_when_preparation_path_cannot_be_inspected(
    trial_reference: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    key = "v0.2.18"
    options = upgrade.settings(trial_reference / upgrade.RUNTIME / "upgrade.json")
    upgrade.upgrade(key, options, prepare_only=True)
    record = upgrade.trial_record(key)
    candidate = Path(json.loads(record.read_text())["candidate"])
    prepared = data_home() / "recipes/first-model/prepared" / key
    prepared.mkdir(parents=True)
    engine = Mock(spec=DockerEngine, endpoint="unix:///fixture.sock")
    engine.identity.return_value = "engine"
    engine.observe.return_value = ""
    monkeypatch.setattr(DockerEngine, "current", lambda **_: engine)
    stat_path = Path.stat

    def unavailable(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if path == prepared:
            raise PermissionError(f"Cannot access {prepared}")
        return stat_path(path, follow_symlinks=follow_symlinks)

    with monkeypatch.context() as restricted:
        restricted.setattr(Path, "stat", unavailable)
        restricted.setattr(Path, "lstat", lambda path: unavailable(path, follow_symlinks=False))
        with pytest.raises(PermissionError, match="Cannot access"):
            upgrade.manage(key, delete=True)

    assert record.is_file()
    assert candidate.is_dir()
    assert prepared.is_dir()
    engine.argv.assert_not_called()


def test_candidate_preserves_relative_data_home(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("LLM_RECIPES_HOME", "my models")
    models = data_home().resolve()
    assert upgrade.candidate_model_args(tmp_path / "trial", models) == ["--models", str(models)]


def test_discover_recipes_refuses_unverified_adoption_in_installed_snapshot(
    trial_reference: Path,
) -> None:
    from launcher import discover_recipes

    prefix = runtime_prefix()
    installed = prefix / "app/recipes"
    upgrade.save(prefix / "selections/first-model.json", [str(trial_reference)])

    with pytest.raises(ValueError, match="Unverified local runtime selection"):
        discover_recipes(installed, name="first-model")

    assert discover_recipes(installed, name="second-model")["second-model"].runtime == "strata"


def test_manage_preserves_canonical_recipe_across_verified_adoption_promotion_and_rollback(
    trial_reference: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import shutil

    from install import install
    from launcher import discover_recipes
    from test_docker_bindings import FakeMountObserver

    key = "v0.2.18"
    options = upgrade.settings(trial_reference / upgrade.RUNTIME / "upgrade.json")
    upgrade.upgrade(key, options, prepare_only=True)
    _record_smoke(key)
    prefix = runtime_prefix()
    app = prefix / "app"
    installed = app / "recipes"
    first, second = "first-model", "second-model"
    original = discover_recipes(installed)
    record = upgrade.trial_record(key)
    candidate = Path(json.loads(record.read_text())["candidate"])
    canonical_manifest = installed / first / "config/launch.json"
    contents = canonical_manifest.read_bytes()
    changed = json.loads(contents)
    changed["port"] += 1
    upgrade.save(canonical_manifest, changed)
    monkeypatch.setattr(upgrade, "check_ready_recipe", lambda *_, **__: None)
    query = upgrade.output
    trial_image = discover_recipes(candidate / "recipes", local=False)[first].image

    def fake_output(*args: str, cwd: Path | None = None) -> str:
        if args[:2] != ("sudo", "docker"):
            return query(*args, cwd=cwd)
        if args[2:4] == ("image", "inspect"):
            if args[-1] in (trial_image, _TRIAL_IMAGE):
                return _TRIAL_IMAGE
            return _BASE_IMAGE
        return ""

    monkeypatch.setattr(upgrade, "output", fake_output)
    monkeypatch.setattr(
        DockerEngine,
        "current",
        lambda **_: FakeMountObserver(lambda *a: fake_output("sudo", "docker", *a)),
    )
    monkeypatch.setenv("HOME", str(trial_reference.parent / "local-home"))

    with pytest.raises(ValueError, match="Verify and adopt"):
        upgrade.manage(key, delete=False)
    with pytest.raises(ValueError, match="canonical recipe inputs"):
        upgrade.manage(key, delete=False, verify_adoption=_verified, recipe_name=first)
    assert not (prefix / "selections").exists()
    canonical_manifest.write_bytes(contents)

    upgrade.manage(key, delete=False, verify_adoption=_verified, recipe_name=first)
    chosen = discover_recipes(installed)
    selected = chosen[first]
    assert selected.directory == original[first].directory
    assert selected.port == original[first].port
    assert selected.image == _TRIAL_IMAGE
    assert chosen[second] == original[second]

    pin = upgrade.RUNTIME / "releases" / key
    shutil.copytree(candidate / pin, trial_reference / pin)
    shutil.copyfile(
        candidate / upgrade.manifest_path(first), trial_reference / upgrade.manifest_path(first)
    )
    assert install(trial_reference, prefix, force=True, with_dependencies=False) == 0
    query("git", "worktree", "remove", str(candidate))
    promoted = discover_recipes(installed)[first]
    assert promoted.runtime_directory == app / pin
    assert promoted.image == selected.image

    base_lock = app / upgrade.LOCK
    original_lock = base_lock.read_bytes()
    base_lock.write_text("{}")
    with pytest.raises(ValueError, match="verified runtime inputs changed"):
        upgrade.manage(key, delete=True)
    assert discover_recipes(installed)[first] == promoted
    base_lock.write_bytes(original_lock)

    upgrade.manage(key, delete=True)

    rolled_back = discover_recipes(installed)
    assert rolled_back[first].image == _BASE_IMAGE
    assert rolled_back[first].runtime == original[first].runtime
    assert rolled_back[first].directory == original[first].directory
    assert rolled_back[second] == original[second]
    assert (app / pin / "runtime.json").is_file()

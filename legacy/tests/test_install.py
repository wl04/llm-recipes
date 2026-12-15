"""Tests for machine roots and runtime installation."""

import json
import shutil
import subprocess
import sys
import venv
from pathlib import Path

import install as install_module
import paths
import pytest
from install import install
from launcher import LaunchOptions, discover_recipes, start_command
from runtime_selection_fixtures import selection_record

REPO = Path(__file__).resolve().parent.parent


@pytest.fixture
def roots(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> dict[str, Path]:
    """Point both roots and HOME at a sandbox tree."""
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("LLM_RECIPES_HOME", raising=False)
    monkeypatch.delenv("LLM_RECIPES_RUNTIME", raising=False)
    return {
        "tmp": tmp_path,
        "home": tmp_path / "home",
        "data": tmp_path / "home/llm-recipes",
        "runtime": tmp_path / "home/.llm-recipes",
    }


def test_paths_default_to_home_llm_recipes_and_runtime_prefix(roots: dict[str, Path]) -> None:
    assert paths.data_home() == roots["data"]
    assert paths.runtime_prefix() == roots["runtime"]
    assert paths.recipe_data_dir(roots["data"], "model-x") == roots["data"] / "recipes/model-x"
    assert paths.logs_dir(roots["data"], "coding") == roots["data"] / "logs/coding"


def test_paths_honor_environment_overrides(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "data"))
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(tmp_path / "app"))

    assert paths.data_home() == tmp_path / "data"
    assert paths.runtime_prefix() == tmp_path / "app"


def test_recipe_data_directory_derives_from_recipe_identifier(tmp_path: Path) -> None:
    runtime = tmp_path / "runtimes/strata"
    (runtime / "scripts").mkdir(parents=True)
    (runtime / "scripts/serve.py").write_text("")
    (runtime / "runtime.json").write_text(
        json.dumps({"adapter": "strata", "engine": "strata", "image": "local/img:1"})
    )
    folder = tmp_path / "recipes/some-model" / "config"
    folder.mkdir(parents=True)
    (folder / "launch.json").write_text(
        json.dumps(
            {"runtime": "strata", "port": 8080, "context": 4096, "draft": "off", "vision": "off"}
        )
    )

    recipe = discover_recipes(tmp_path / "recipes")["some-model"]

    assert recipe.data_subpath == Path("recipes/some-model")


def test_models_mount_contains_no_code_directories() -> None:
    recipes = discover_recipes(REPO / "recipes")
    recipe = recipes["strata-qwen3.8-flash-next-ista-iq3-xxs"]

    command = start_command(
        recipe,
        LaunchOptions(
            recipe.name, Path("/data/models"), Path("/data/logs"), 131072, "on", "cpu", 8080
        ),
        groups=[],
        uid=1000,
        gid=1000,
    )

    models_mounts = [
        part
        for part in command
        if part.startswith("type=bind") and part.endswith("dst=/models,readonly")
    ]
    assert [str(Path("/data/models"))] == [
        mount.removeprefix("type=bind,src=").split(",dst=")[0] for mount in models_mounts
    ]
    assert not any(str(REPO) in part for part in models_mounts)


def make_checkout(root: Path) -> None:
    (root / "scripts").mkdir(parents=True)
    (root / "scripts/launch.py").write_text("print('launch')\n")
    (root / "recipes/alpha").mkdir(parents=True)
    (root / "runtimes").mkdir()
    (root / "assets").mkdir()
    (root / "templates").mkdir()
    (root / "tests").mkdir()
    (root / "tests/test_x.py").write_text("")
    (root / ".venv").mkdir()
    (root / "pyproject.toml").write_text("")


def test_install_copies_runtime_subset_and_writes_version_stamp(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    monkeypatch.setattr(install_module, "running_instances", list)

    code = install(checkout, roots["runtime"], force=False, with_dependencies=False)

    app = roots["runtime"] / "app"
    assert code == 0
    assert (app / "scripts/launch.py").is_file()
    assert (app / "recipes/alpha").is_dir()
    assert not (app / "tests").exists()
    assert not (app / ".venv").exists()
    stamp = json.loads((app / "VERSION").read_text())
    assert stamp["repo_commit"] is None
    assert stamp["installed_at"]
    shim = (roots["runtime"] / "bin/llm-recipes").read_text()
    assert sys.executable in shim
    assert (roots["home"] / ".local/bin/llm-recipes").is_symlink()


def test_skip_deps_installs_both_commands_with_existing_interpreter(roots: dict[str, Path]) -> None:
    install(REPO, roots["runtime"], force=True, with_dependencies=False)

    for name in ("llm-recipes", "llm-recipes-baseline"):
        result = subprocess.run(
            [roots["home"] / ".local/bin" / name, "--help"],
            check=False,
            cwd=roots["home"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        assert result.returncode == 0, result.stderr
        assert "usage:" in result.stdout


@pytest.mark.parametrize("stale_prefix", [False, True])
def test_installed_shims_bind_their_prefix_without_changing_the_data_root(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, stale_prefix: bool
) -> None:
    prefix = roots["tmp"] / "custom prefix 'quoted' "
    data = roots["tmp"] / "custom data"
    scripts = prefix / "app/scripts"
    scripts.mkdir(parents=True)
    shutil.copyfile(REPO / "scripts/paths.py", scripts / "paths.py")
    payload = (
        "from paths import runtime_prefix, data_home\nprint(runtime_prefix())\nprint(data_home())\n"
    )
    for script in install_module.COMMANDS.values():
        (scripts / script).write_text(payload)
    if stale_prefix:
        monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(roots["runtime"]))
    monkeypatch.setenv("LLM_RECIPES_HOME", str(data))
    install_module.write_shims(prefix, Path(sys.executable))

    for name in install_module.COMMANDS:
        observed = subprocess.check_output([roots["home"] / ".local/bin" / name], text=True)
        assert observed.splitlines() == [str(prefix), str(data)]


def test_skip_deps_preserves_active_install_when_interpreter_lacks_dependencies(
    roots: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    prefix = roots["runtime"]
    install(checkout, prefix, force=True, with_dependencies=False)
    app = prefix / "app/scripts/launch.py"
    shim = prefix / "bin/llm-recipes"
    before = (app.read_bytes(), shim.read_bytes())
    (checkout / "scripts/launch.py").write_text("updated")
    bare = tmp_path / "bare"
    venv.EnvBuilder(with_pip=False).create(bare)
    monkeypatch.setattr(sys, "executable", str(bare / "bin/python"))
    monkeypatch.setattr(install_module, "repo_root", lambda: checkout)

    code = install_module.main(["install", "--force", "--skip-deps"])

    assert code == 1
    assert "--skip-deps requires" in capsys.readouterr().err
    assert (app.read_bytes(), shim.read_bytes()) == before
    assert not (prefix / "app.prev").exists()


@pytest.mark.parametrize("alias", [False, True])
def test_install_preserves_active_snapshot_when_checkout_overlaps_model_data(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, alias: bool
) -> None:
    checkout = roots["data"]
    make_checkout(checkout)
    weight = checkout / "recipes/alpha/weight.gguf"
    weight.write_bytes(b"model data")
    if alias:
        link = roots["tmp"] / "data-alias"
        link.symlink_to(checkout, target_is_directory=True)
        monkeypatch.setenv("LLM_RECIPES_HOME", str(link))
    app = roots["runtime"] / "app"
    app.mkdir(parents=True)
    marker = app / "active"
    marker.write_text("keep")

    with pytest.raises(ValueError, match=r"model data.*checkout") as error:
        install(checkout, roots["runtime"], force=True, with_dependencies=False)

    assert str(checkout) in str(error.value)
    assert str(paths.data_home()) in str(error.value)
    assert marker.read_text() == "keep"
    assert weight.read_bytes() == b"model data"
    assert not (roots["runtime"] / "app.new").exists()


def test_install_refuses_swap_with_running_instances(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    monkeypatch.setattr(install_module, "running_instances", lambda: ["llm-recipes-alpha"])

    code = install(checkout, roots["runtime"], force=False, with_dependencies=False)

    assert code == 1
    assert not (roots["runtime"] / "app").exists()


def test_install_force_proceeds_and_keeps_previous_snapshot(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    monkeypatch.setattr(install_module, "running_instances", lambda: ["llm-recipes-alpha"])

    assert install(checkout, roots["runtime"], force=True, with_dependencies=False) == 0
    (checkout / "scripts/launch.py").write_text("print('second')\n")
    assert install(checkout, roots["runtime"], force=True, with_dependencies=False) == 0

    assert (roots["runtime"] / "app/scripts/launch.py").read_text() == "print('second')\n"
    assert (roots["runtime"] / "app.prev/scripts/launch.py").read_text() == "print('launch')\n"


def test_install_records_dirty_revision_when_checkout_files_are_modified(
    roots: dict[str, Path], tmp_path: Path
) -> None:
    from baseline import host, importer

    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    for args in (
        ["init", "--quiet"],
        ["add", "."],
        [
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.invalid",
            "commit",
            "--no-gpg-sign",
            "-qm",
            "Fixture",
        ],
    ):
        subprocess.run(["git", "-C", checkout, *args], check=True, timeout=10)
    prefix = roots["runtime"]

    install(checkout, prefix, force=True, with_dependencies=False)
    (checkout / "scripts/launch.py").write_text("print('changed')\n")
    install(checkout, prefix, force=True, with_dependencies=False)

    clean = host.repository_revision(prefix / "app.prev")
    dirty = host.repository_revision(prefix / "app")
    assert clean is not None
    assert dirty is not None
    assert clean["commit"] == dirty["commit"]
    assert clean["dirty"] is False
    assert dirty["dirty"] is True
    assert importer.git_revision(prefix / "app") == {"commit": dirty["commit"], "dirty": True}


def test_repository_revision_falls_back_to_version_stamp_without_git(
    tmp_path: Path,
) -> None:
    import baseline.host as host

    (tmp_path / "VERSION").write_text(
        json.dumps({"repo_commit": "a" * 40, "installed_at": "x", "version": "1"})
    )

    def failing_git(_command: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(_command, returncode=1, stdout="", stderr="")

    assert host.repository_revision(tmp_path, run=failing_git) == {
        "commit": "a" * 40,
        "dirty": None,
        "source": "install",
    }


def test_main_lists_only_install_in_command_help(capsys: pytest.CaptureFixture[str]) -> None:
    with pytest.raises(SystemExit) as result:
        install_module.main(["--help"])

    assert result.value.code == 0
    assert "{install}" in capsys.readouterr().out


def test_install_preserves_unrelated_executable_before_swap(
    roots: dict[str, Path], tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    executable = roots["home"] / ".local/bin/llm-recipes"
    executable.parent.mkdir(parents=True)
    executable.write_text("other tool")
    with pytest.raises(RuntimeError, match="refusing"):
        install(checkout, roots["runtime"], force=True, with_dependencies=False)
    assert executable.read_text() == "other tool"
    assert not (roots["runtime"] / "app").exists()


def test_install_restores_snapshot_when_shim_activation_fails(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    install(checkout, roots["runtime"], force=True, with_dependencies=False)
    (checkout / "scripts/launch.py").write_text("print('new')")

    def fail(_prefix: Path, _runtime_python: Path) -> None:
        raise OSError("activation failed")

    monkeypatch.setattr(install_module, "write_shims", fail)
    with pytest.raises(OSError, match="activation failed"):
        install(checkout, roots["runtime"], force=True, with_dependencies=False)
    assert (roots["runtime"] / "app/scripts/launch.py").read_text() == "print('launch')\n"


def test_install_refuses_concurrent_install_without_touching_staging(
    roots: dict[str, Path], tmp_path: Path
) -> None:
    import fcntl

    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    roots["runtime"].mkdir(parents=True)
    staging = roots["runtime"] / "app.new"
    staging.mkdir()
    (staging / "keep").touch()
    with (roots["runtime"] / ".install.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        with pytest.raises(RuntimeError, match="installation"):
            install(checkout, roots["runtime"], force=True, with_dependencies=False)
    assert (staging / "keep").exists()


def test_install_refuses_a_redirected_installation_guard(
    roots: dict[str, Path],
    tmp_path: Path,
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    prefix = roots["runtime"]
    prefix.mkdir(parents=True)
    external = tmp_path / "external-lock"
    external.touch()
    (prefix / ".install.lock").symlink_to(external)

    with pytest.raises((ValueError, OSError), match=r"\.install\.lock"):
        install(checkout, prefix, force=True, with_dependencies=False)

    assert not (prefix / "app").exists()
    assert not (prefix / "app.new").exists()


@pytest.mark.parametrize(
    "drift", [None, "runtime.json", "versions.lock.json", "requirements.lock", "serve.py"]
)
def test_selection_promotions_preserve_image_and_history_only_when_inputs_match(
    tmp_path: Path, drift: str | None
) -> None:
    staging = tmp_path / "staging"
    adopted = tmp_path / "adopted"
    prefix = tmp_path / "prefix"
    app = prefix / "app"
    for checkout in (app, staging, adopted):
        shutil.copytree(REPO / "recipes/comfyui", checkout / "recipes/comfyui")
        shutil.copytree(REPO / "runtimes/comfyui", checkout / "runtimes/comfyui")
        recipe = discover_recipes(checkout / "recipes", local=False)["comfyui"]
        target = recipe.runtime_directory / "container/requirements.lock"
        shutil.copyfile(recipe.runtime_source / "container/requirements.lock", target)
    manifest_path = app / "recipes/comfyui/config/launch.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["runtime"] = "comfyui"
    manifest_path.write_text(json.dumps(manifest))
    stack = selection_record(prefix, "comfyui", tmp_path / "models", adopted)
    shutil.copyfile(app / "VERSION", staging / "VERSION")
    overlay = prefix / "selections/comfyui.json"
    overlay.parent.mkdir()
    overlay.write_text(json.dumps(stack.record()))
    recipe = discover_recipes(staging / "recipes", local=False)["comfyui"]
    if drift == "serve.py":
        # Both prior and adopted releases use the same installed serving code.
        (recipe.runtime_source / "scripts/serve.py").write_text("changed")
        with pytest.raises(ValueError, match="Cannot preserve verified selection"):
            install_module.selection_promotions(staging, prefix)
        return
    if drift:
        folder = recipe.runtime_directory
        path = folder / drift if drift == "runtime.json" else folder / "container" / drift
        path.write_bytes(path.read_bytes() + b"\n")

    matches = install_module.selection_promotions(staging, prefix)

    if drift:
        assert matches == {}
    else:
        promoted = matches[overlay].stack
        assert promoted.active.source == "installed"
        assert promoted.active.image == stack.active.image
        assert promoted.baseline == stack.baseline
        assert promoted.entries[0].smoke == stack.entries[0].smoke
    assert json.loads(overlay.read_text()) == json.loads(json.dumps(stack.record()))


def test_install_runs_venv_entrypoint_after_snapshot_swap(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    prefix = roots["runtime"] / "spaces ' and $literal"

    def create(path: Path, _python: str) -> None:
        venv.EnvBuilder(with_pip=False).create(path)
        probe = path / "bin/probe"
        # Shell trampoline handles long paths and spaces like installed entry points do.
        import shlex

        probe.write_text(
            "#!/bin/sh\nexec " + shlex.quote(str(path / "bin/python")) + " -c 'print(42)'\n"
        )
        probe.chmod(0o755)

    monkeypatch.setattr(install_module, "create_venv", create)
    install(checkout, prefix, force=True, with_dependencies=True)
    result = subprocess.run(
        [str(prefix / "app/.venv/bin/probe")], check=False, capture_output=True, text=True
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "42"
    result = subprocess.run(
        [str(roots["home"] / ".local/bin/llm-recipes")], check=False, capture_output=True, text=True
    )
    assert result.returncode == 0
    assert result.stdout.strip() == "launch"


@pytest.mark.parametrize("existing", [False, True])
def test_install_restores_shims_after_partial_activation(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path, existing: bool
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    prefix = roots["runtime"]
    if existing:
        install(checkout, prefix, force=True, with_dependencies=False)
    shim = prefix / "bin/llm-recipes"
    old = shim.read_bytes() if existing else None
    original = install_module.write_shims

    def fail_after_writing(path: Path, runtime_python: Path) -> None:
        original(path, runtime_python)
        shim.write_text("incomplete")
        raise OSError("shim failure")

    monkeypatch.setattr(install_module, "write_shims", fail_after_writing)
    with pytest.raises(OSError, match="shim failure"):
        install(checkout, prefix, force=True, with_dependencies=False)

    if existing:
        assert shim.read_bytes() == old
        assert (roots["home"] / ".local/bin/llm-recipes").resolve() == shim
        assert (prefix / "app/scripts/launch.py").exists()
    else:
        assert not shim.exists()
        assert not (roots["home"] / ".local/bin/llm-recipes").is_symlink()
        assert not (prefix / "app").exists()


def test_install_keeps_active_environment_when_new_dependencies_fail(
    roots: dict[str, Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)

    def create(path: Path, _python: str) -> None:
        path.mkdir(parents=True)

    monkeypatch.setattr(install_module, "create_venv", create)
    install(checkout, roots["runtime"], force=True, with_dependencies=True)
    active = (roots["runtime"] / "app/.venv").resolve()
    monkeypatch.setattr(install_module, "RUNTIME_REQUIREMENTS", ("test-package==1",))

    def fail(path: Path, _python: str) -> None:
        path.mkdir(parents=True)
        raise RuntimeError("dependency install failed")

    monkeypatch.setattr(install_module, "create_venv", fail)
    with pytest.raises(RuntimeError, match="dependency install failed"):
        install(checkout, roots["runtime"], force=True, with_dependencies=True)
    assert (roots["runtime"] / "app/.venv").resolve() == active
    assert (active / ".ready").exists()
    assert not (roots["runtime"] / "app.new").exists()


def test_install_preserves_unrelated_symlink(roots: dict[str, Path], tmp_path: Path) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    link = roots["home"] / ".local/bin/llm-recipes"
    link.parent.mkdir(parents=True)
    link.symlink_to("/another/install")
    with pytest.raises(RuntimeError, match="unrelated"):
        install(checkout, roots["runtime"], force=True, with_dependencies=False)
    assert link.readlink() == Path("/another/install")


def test_main_refreshes_credentials_before_inspecting_containers(
    roots: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    checkout = tmp_path / "checkout"
    make_checkout(checkout)
    monkeypatch.setattr(install_module, "repo_root", lambda: checkout)
    authenticated = False

    def authenticate() -> None:
        nonlocal authenticated
        authenticated = True

    def running() -> list[str]:
        assert authenticated, "Docker inspection needs refreshed credentials"
        return []

    monkeypatch.setattr(install_module, "refresh_sudo_ticket", authenticate, raising=False)
    monkeypatch.setattr(install_module, "running_instances", running)
    assert install_module.main(["install", "--skip-deps"]) == 0


@pytest.mark.parametrize(
    ("error", "message"),
    [
        (FileNotFoundError(2, "No such file or directory", "sudo"), "sudo"),
        (subprocess.TimeoutExpired(["docker", "ps"], 120), "timed out"),
        (PermissionError(13, "Permission denied", "/protected/prefix"), "/protected/prefix"),
    ],
)
def test_main_reports_expected_failure_without_traceback(
    error: Exception,
    message: str,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    def fail(*args: object, **kwargs: object) -> int:
        raise error

    monkeypatch.setattr(install_module, "install", fail)
    assert install_module.main(["install", "--force"]) == 1
    output = capsys.readouterr()
    assert message in output.err
    assert "Traceback" not in output.err
    assert output.out == ""


def test_main_stops_before_install_when_credentials_rejected(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def reject() -> None:
        raise ValueError("sudo credentials were not accepted")

    def unexpected(*args: object, **kwargs: object) -> int:
        pytest.fail("installation must not begin after rejected credentials")

    monkeypatch.setattr(install_module, "refresh_sudo_ticket", reject, raising=False)
    monkeypatch.setattr(install_module, "install", unexpected)
    assert install_module.main(["install"]) == 1
    assert "sudo credentials" in capsys.readouterr().err


def test_running_instances_reports_missing_docker(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        install_module,
        "run_process",
        lambda command: subprocess.CompletedProcess(
            command, 1, "", "sudo: docker: command not found"
        ),
    )
    with pytest.raises(RuntimeError, match="docker: command not found"):
        install_module.running_instances()


def test_install_refuses_unverified_legacy_paths_without_replacing_snapshot(
    roots: dict[str, Path],
    tmp_path: Path,
) -> None:
    prefix = roots["runtime"]
    checkout = tmp_path / "main"
    make_checkout(checkout)
    install(checkout, prefix, force=True, with_dependencies=False)
    directory = prefix / "selections"
    directory.mkdir()
    record = directory / "unverified.json"
    record.write_text('["/old-trial"]')
    (checkout / "scripts/launch.py").write_text("updated")

    with pytest.raises(ValueError, match="Unverified local runtime selection"):
        install(checkout, prefix, force=True, with_dependencies=False)

    assert record.read_text() == '["/old-trial"]'
    assert (prefix / "app/scripts/launch.py").read_text() == "print('launch')\n"


def test_activate_snapshot_restores_snapshot_and_receipts_when_publication_fails(
    roots: dict[str, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = roots["runtime"]
    checkout = tmp_path / "main"
    make_checkout(checkout)
    install(checkout, prefix, force=True, with_dependencies=False)
    (checkout / "scripts/launch.py").write_text("updated")
    install_module.build_snapshot(checkout, prefix / "app.new")
    app = prefix / "app"
    for name in ("first", "second"):
        shutil.copytree(REPO / "recipes/comfyui", app / "recipes" / name)
    shutil.copytree(REPO / "runtimes/comfyui", app / "runtimes/comfyui")
    directory = prefix / "selections"
    directory.mkdir()
    first, second = directory / "first.json", directory / "second.json"
    first.write_text("original first")
    second.write_text("original second")
    changes = {
        path: selection_record(prefix, path.stem, tmp_path / "models", app)
        for path in (first, second)
    }
    from launcher import write_json_atomic

    def fail_second(path: Path, value: object) -> None:
        if path == second:
            raise OSError("cannot publish second selection")
        write_json_atomic(path, value)

    monkeypatch.setattr(install_module, "write_json_atomic", fail_second)
    with pytest.raises(OSError, match="cannot publish second selection"):
        install_module.activate_snapshot(prefix, changes, Path(sys.executable))

    assert first.read_text() == "original first"
    assert second.read_text() == "original second"
    assert (app / "scripts/launch.py").read_text() == "print('launch')\n"


def test_install_reports_exact_worktree_and_release_for_partial_history_promotion(
    roots: dict[str, Path],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    prefix = roots["runtime"]
    app = prefix / "app"
    checkout, older, active = (tmp_path / name for name in ("checkout", "older", "active"))
    for root in (app, checkout, older, active):
        shutil.copytree(REPO / "recipes/comfyui", root / "recipes/comfyui")
        shutil.copytree(REPO / "runtimes/comfyui", root / "runtimes/comfyui")
    original = discover_recipes(checkout / "recipes", local=False)["comfyui"]
    other_runtime = "comfyui/releases/v99.0.0"
    shutil.copytree(original.runtime_directory, active / "runtimes" / other_runtime)
    manifest_path = active / "recipes/comfyui/config/launch.json"
    manifest = json.loads(manifest_path.read_text())
    manifest["runtime"] = other_runtime
    manifest_path.write_text(json.dumps(manifest))
    registry = tmp_path / "registry"
    monkeypatch.setattr(install_module, "git_common_directory", lambda _: registry)
    stack = selection_record(prefix, "comfyui", roots["data"], older, active, registry=registry)
    receipt = prefix / "selections/comfyui.json"
    receipt.parent.mkdir()
    receipt.write_text(json.dumps(stack.record()))

    assert install(checkout, prefix, force=True, with_dependencies=False) == 0

    output = capsys.readouterr().out
    assert f"{original.runtime} from {older}" in output
    assert str(active) not in output
    selected = discover_recipes(app / "recipes", prefix=prefix)["comfyui"]
    assert selected.runtime == other_runtime
    assert selected.runtime_directory == active / "runtimes" / other_runtime

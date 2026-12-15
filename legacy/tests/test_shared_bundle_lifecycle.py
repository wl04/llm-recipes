import hashlib
import json
import os
import shlex
import shutil
import sys
from pathlib import Path

import launch
import pytest
from build_runtime import plan_build
from doctor import Finding
from shared_bundle_docker import bind, read, write

ROOT = Path(__file__).resolve().parents[1]
WEIGHT = Path("models/tiny/model-00001-of-00001.gguf")
PAYLOAD = b"fixture locked GGUF"


def _fixture_recipes(checkout: Path) -> Path:
    runtime = checkout / "runtimes/strata"
    shutil.copytree(ROOT / "runtimes/strata", runtime, ignore=shutil.ignore_patterns("__pycache__"))
    for name, port in (("alpha", 8001), ("beta", 8002)):
        folder = checkout / "recipes" / name / "config"
        folder.mkdir(parents=True)
        write(
            folder / "launch.json",
            {"runtime": "strata", "port": port, "context": 4096, "draft": "off", "vision": "off"},
        )
        write(
            folder / "models.lock.json",
            {
                "model_id": "tiny",
                "repository": "fixture/tiny",
                "revision": "a" * 40,
                "files": [
                    {
                        "path": WEIGHT.name,
                        "size_bytes": len(PAYLOAD),
                        "sha256": hashlib.sha256(PAYLOAD).hexdigest(),
                    }
                ],
                "mtp": {"revision": "b" * 40},
            },
        )
        pack = f"/models/recipes/{name}/packs/iq3_xxs"
        write(
            folder / "strata.json",
            {
                "args": [
                    "--native",
                    str(Path("/models") / WEIGHT),
                    "--ple-gguf",
                    str(Path("/models") / WEIGHT),
                    "--pack",
                    pack,
                ],
                "tokenizer": f"{pack}/tokenizer",
                "port": port,
                "model_name": "tiny",
            },
        )
    return runtime


def _fake_docker(monkeypatch: pytest.MonkeyPatch, root: Path, runtime: Path) -> Path:
    commands = root / "bin"
    commands.mkdir()
    state = root / "docker-state"
    state.mkdir()
    write(state / "containers.json", {})
    sudo = commands / "sudo"
    sudo.write_text(
        '#!/bin/sh\nset -eu\ncase "$1" in -v) exit 0;; -n) shift;; esac\n'
        'case "$1" in docker|realpath) exec "$@";; *) exit 97;; esac\n'
    )
    docker = commands / "docker"
    docker.write_text(
        f"#!/bin/sh\nset -eu\nexec {shlex.quote(sys.executable)} "
        f'{shlex.quote(str(Path(__file__).with_name("shared_bundle_docker.py")))} "$@"\n'
    )
    for command in (sudo, docker):
        command.chmod(0o700)
    monkeypatch.setenv("PATH", f"{commands}:{os.environ['PATH']}")
    monkeypatch.setenv("PYTHONPATH", f"{ROOT / 'scripts'}:{runtime / 'scripts'}")
    monkeypatch.setenv("FAKE_DOCKER_STATE", str(state))
    image = read(runtime / "runtime.json")["image"]
    monkeypatch.setenv("FAKE_IMAGE_TAG", image)
    monkeypatch.setenv(
        "FAKE_BUILD_FINGERPRINT", plan_build(runtime, runtime, image=image).fingerprint
    )
    monkeypatch.setattr("doctor.check_devices", lambda *_: Finding("GPU", "PASS", "fixture"))
    monkeypatch.setattr("launch.gpu_groups", list)
    monkeypatch.setattr("launcher.host_facts.collect", lambda **_kwargs: {})
    return state


def _snapshot(path: Path) -> tuple[bytes, int, int, int, int, int]:
    info = path.stat()
    return (
        path.read_bytes(),
        info.st_dev,
        info.st_ino,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
    )


def _live_mounts(state: Path, name: str, source: Path, data: Path) -> None:
    (observed,) = [
        item
        for item in read(state / "containers.json").values()
        if item["Name"] == "llm-recipes-" + name
    ]
    assert observed["State"]["Status"] == "running"
    assert bind(observed, Path("/models") / WEIGHT) == (source, False)
    assert bind(observed, Path(f"/models/recipes/{name}/prepared/base")) == (
        data / "recipes" / name / "prepared/base",
        False,
    )
    assert bind(observed, Path("/logs")) == (data / "logs" / name, True)


@pytest.fixture
def shared_bundle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner_only_umask: None
) -> tuple[Path, Path, Path, Path]:
    checkout, prefix, data = (tmp_path / name for name in ("checkout", "prefix", "data"))
    state = _fake_docker(monkeypatch, tmp_path, _fixture_recipes(checkout))
    monkeypatch.setattr(launch, "ROOT", checkout)
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(prefix))
    monkeypatch.setenv("LLM_RECIPES_HOME", str(data))
    source = data / WEIGHT
    source.parent.mkdir(parents=True)
    source.write_bytes(PAYLOAD)
    return state, prefix, data, source


def test_recipe_lifecycle_keeps_one_read_only_bundle_after_removing_both_consumers(
    shared_bundle: tuple[Path, Path, Path, Path], capsys: pytest.CaptureFixture[str]
) -> None:
    state, prefix, data, source = shared_bundle
    cache = data / ".cache/untouched"
    cache.parent.mkdir()
    cache.write_bytes(b"shared cache")
    protected = {path: _snapshot(path) for path in (source, cache)}

    def operation(action: str, recipe: str, *flags: str) -> int:
        return launch.main([action, recipe, "--models", str(data), *flags])

    receipts = {}
    packs = []
    for name in ("alpha", "beta"):
        assert operation("prepare", name, "--dry-run") == 0
        assert not (data / "recipes" / name).exists()
        records_before = set(state.glob("*.mounts"))
        assert operation("prepare", name, "--yes") == 0
        (observed_path,) = set(state.glob("*.mounts")) - records_before
        observed = read(observed_path)
        assert bind(observed, Path("/models") / WEIGHT) == (source, False)
        recipe_data = data / "recipes" / name
        assert bind(observed, Path("/models/recipes") / name) == (recipe_data, True)
        assert "--network=none" in read(observed_path.with_suffix(".command"))
        prepared = recipe_data / "prepared/base"
        receipts[name] = _snapshot(prepared / "prepared.json")
        packs.append(prepared / "packs/iq3_xxs/dense.bin")
        assert operation("start", name, "--detach") == 0
        _live_mounts(state, name, source, data)

    assert not packs[0].samefile(packs[1])
    for path in (data / "recipes").rglob("*"):
        assert not path.is_symlink()
        assert path.suffix != ".gguf"
        if path.is_file():
            assert path.read_bytes() != PAYLOAD
    assert operation("remove", "alpha", "--yes") == 1
    assert "A container still mounts removal scope" in capsys.readouterr().err
    assert _snapshot(data / "recipes/alpha/prepared/base/prepared.json") == receipts["alpha"]

    stopped = read(state / "containers.json")
    (stopped_alpha,) = [item for item in stopped.values() if item["Name"] == "llm-recipes-alpha"]
    assert launch.main(["stop", "alpha"]) == 0
    assert launch.main(["stop", "beta"]) == 0
    assert read(state / "containers.json") == {}
    stopped_alpha["State"]["Status"] = "exited"
    write(state / "containers.json", {stopped_alpha["Id"]: stopped_alpha})
    assert operation("remove", "alpha", "--yes") == 1
    assert "A container still mounts removal scope" in capsys.readouterr().err
    assert (data / "recipes/alpha").is_dir()
    write(state / "containers.json", {})
    assert operation("remove", "alpha", "--dry-run", "--json") == 0
    preview = json.loads(capsys.readouterr().out)
    assert all(
        not Path(item["path"]).is_relative_to(source.parent) for item in preview["artifacts"]
    )
    assert "transfers" not in preview
    assert operation("remove", "alpha", "--yes") == 0
    assert not (data / "recipes/alpha").exists()
    assert _snapshot(data / "recipes/beta/prepared/base/prepared.json") == receipts["beta"]
    assert operation("start", "beta", "--detach") == 0
    _live_mounts(state, "beta", source, data)
    assert len(list(state.glob("*.mounts"))) == 2
    assert launch.main(["stop", "beta"]) == 0
    assert operation("remove", "beta", "--yes") == 0
    assert not (data / "recipes/beta").exists()
    assert {path: _snapshot(path) for path in protected} == protected
    assert not list((prefix / "operations/removal").iterdir())


@pytest.mark.parametrize("operation", ["start", "prepare"])
def test_launcher_blocks_mutation_with_an_unsupported_removal_journal(
    shared_bundle: tuple[Path, Path, Path, Path], capsys: pytest.CaptureFixture[str], operation: str
) -> None:
    state, prefix, data, source = shared_bundle
    base = ["alpha", "--models", str(data)]
    assert launch.main(["prepare", *base, "--yes"]) == 0
    known_jobs = set((prefix / "operations/preparation").iterdir())
    receipt = data / "recipes/alpha/prepared/base/prepared.json"
    before = _snapshot(receipt)
    journal = prefix / "operations/removal" / ("a" * 32) / "deletion.json"
    journal.parent.mkdir(parents=True)
    write(journal, {"schema": 3})
    capsys.readouterr()

    if operation == "start":
        with pytest.raises(SystemExit) as stopped:
            launch.main([operation, *base, "--detach"])
        assert stopped.value.code == 2
    else:
        assert launch.main([operation, "beta", "--models", str(data), "--yes"]) == 1

    assert "requires reconciliation" in capsys.readouterr().err
    assert read(state / "containers.json") == {}
    assert len(list(state.glob("*.mounts"))) == 1
    assert set((prefix / "operations/preparation").iterdir()) == known_jobs
    assert _snapshot(receipt) == before
    assert source.read_bytes() == PAYLOAD
    assert read(journal) == {"schema": 3}

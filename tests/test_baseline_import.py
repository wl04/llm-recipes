"""Tests for importing a completed baseline run as a repository experiment."""

import hashlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import generate_configurations as gen
import pytest
import yaml
from baseline import importer

ROOT = Path(__file__).resolve().parents[1]
RECIPE = "tabbyapi-qwen3.8-27b-exl3"
POLICY = {
    "temperature": 1.0,
    "top_k": 20,
    "top_p": 0.95,
    "min_p": 0.0,
    "repetition_penalty": 1.0,
    "presence_penalty": 0.0,
}
SYSTEM: dict[str, Any] = {
    "hostname": "ubuntu-ws",
    "os": {"name": "Ubuntu", "version": "26.10"},
    "kernel": "7.3.0-10-generic",
    "cpu": {"model": "AMD Ryzen 7 9800X3D 8-Core Processor", "cores": 16},
    "memory": {"total_gib": 59.24},
    "gpu": {
        "driver": "amdgpu",
        "model": "Navi 48 [Radeon RX 9070/9070 XT/9070 GRE] (rev cf)",
        "pci_vendor": "0x1002",
        "pci_device": "0x7550",
        "vram_total_gib": 15.92,
        "vram_used_gib": 0.5,
        "gfx_arch": "gfx1201",
    },
}
FACTS: dict[str, Any] = {
    "schema_version": 1,
    "started_at": "2026-11-15T18:18:00+00:00",
    "runtime": "exllamav3-tabbyapi",
    "adapter": "tabbyapi",
    "options": {"port": 8080, "context": 65536, "draft": "on", "vision": "cpu"},
    "config_hashes": {},
    "image": {
        "reference": "llm-recipes/exl3-rdna4:probe",
        "image_id": "sha256:aaa",
        "base_digest": "sha256:ddd",
    },
    "host": SYSTEM,
}


def _results() -> dict[str, Any]:
    return {
        "schema_version": 1,
        "suite_version": "1.5.0",
        "recipe": RECIPE,
        "run": {
            "id": "2026-11-15-1818",
            "started_at": "2026-11-15T18:18:00+00:00",
            "status": "complete",
        },
        "policy": {
            "suite": {"seed": 1, "cache": "Off", "max_output_tokens": "Off"},
            "performance": POLICY,
            "thinking": "disabled",
            "thinking_request": {"chat_template_kwargs": {"enable_thinking": False}},
            "request_extra": {"chat_template_kwargs": {"enable_thinking": False}},
            "sources": {"thinking": "Recipe config"},
        },
        "server": {
            "kind": "tabbyapi",
            "model": "qwen3.8-27b-exl3",
            "context_tokens": 65536,
            "startup_seconds": 30.0,
        },
        "functional": [],
        "phases": [{"id": "functional", "status": "skipped", "metrics": {}}],
        "cases": [{"id": "p", "status": "ok", "runs": 1, "metrics": {}}],
        "boot": {
            "ready_after_seconds": 10.0,
            "ready_attempts": 3,
            "checks": [
                {"path": "/v1/models", "status": 200, "latency_ms": 5.0},
                {"path": "/v1/models", "status": 200, "latency_ms": 5.0},
                {"path": "/v1/chat/completions", "status": 200, "latency_ms": 5.0},
                {"path": "/v1/token/encode", "status": 404, "latency_ms": 1.0},
            ],
        },
    }


def _meta(**overrides: Any) -> dict[str, Any]:
    meta: dict[str, Any] = {
        "schema_version": 1,
        "suite_version": "1.5.0",
        "recipe": RECIPE,
        "run": {"id": "2026-11-15-1818", "status": "complete"},
        "server": {"kind": "tabbyapi"},
        "policy": {"performance": POLICY},
        "host": {
            "hostname": "ubuntu-ws",
            "python": "3.12.13",
            "revision": {"commit": "abc123def", "branch": "main", "dirty": False},
            "system": SYSTEM,
        },
        "launch": {"port": 8080, "context": 65536, "draft": "on", "vision": "cpu"},
        "container": None,
        "launch_facts": FACTS,
    }
    meta.update(overrides)
    return meta


def _make_repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    config = root / "recipes" / RECIPE / "config"
    config.mkdir(parents=True)
    (config / "launch.json").write_text(
        json.dumps(
            {
                "runtime": "exllamav3-tabbyapi",
                "port": 8080,
                "context": 4096,
                "draft": "off",
                "vision": "off",
            }
        )
    )
    (config / "models.lock.json").write_text(
        json.dumps(
            {
                "target": {
                    "repo_id": "ExaAI/Qwen3.8-27B-EXL3",
                    "revision": "rev1",
                    "files": ["model-00001.safetensors", "index.json"],
                },
                "draft": {"repo_id": "ExaAI/Draft", "revision": "rev2"},
                "conversion": {"arguments": ["--quant", "q8_0"]},
            }
        )
    )
    (config / "pi.models.json").write_text(
        json.dumps({"providers": {"local": {"models": [{"id": "m", "name": "Qwen3.8-27B EXL3"}]}}})
    )
    (config / "tabby.yml").write_text(
        "model:\n  cache_size: 4096\n  cache_mode: q4_0\n  chunk_size: 2048\n"
        "  max_batch_size: 1\n  tensor_parallel: 1\n"
    )
    recipe_index = root / "recipes" / RECIPE / "recipe.md"
    recipe_index.write_text(f"## Experiments\n\n{gen.INDEX_START}\n\n{gen.INDEX_END}\n")
    runtime = root / "runtimes" / "exllamav3-tabbyapi"
    (runtime / "container").mkdir(parents=True)
    (runtime / "runtime.json").write_text(
        json.dumps(
            {
                "adapter": "tabbyapi",
                "engine": "exllamav3",
                "engine_version": "1.6.6",
                "image": "llm-recipes/exl3:probe",
            }
        )
    )
    (runtime / "container" / "versions.lock.json").write_text(
        json.dumps(
            {
                "base_image": "docker.io/rocm/pytorch:rocm7.10.0_ubuntu24.04_py3.12@sha256:ddd",
                "torch_version": "2.14.0+rocm7.1.0",
                "python_version": "3.12.3",
                "sources": {
                    "exllamav3": {
                        "repository": "https://github.com/exllamav3/exllamav3",
                        "revision": "1111111111111111111111111111111111111111",
                    },
                    "tabbyAPI": {
                        "repository": "https://github.com/aredden/tabbyapi",
                        "revision": "2222222222222222222222222222222222222222",
                    },
                },
            }
        )
    )
    shutil.copytree(ROOT / "templates", root / "templates")
    return root


def _make_run(
    tmp_path: Path, results: dict[str, Any] | None = None, meta: dict[str, Any] | None = None
) -> Path:
    run_dir = tmp_path / "baselines" / RECIPE / "2026-11-15-1818"
    run_dir.mkdir(parents=True)
    (run_dir / "results.json").write_text(json.dumps(results or _results()))
    (run_dir / "meta.json").write_text(json.dumps(meta or _meta()))
    return run_dir


def test_import_creates_a_complete_experiment_folder(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_repo(tmp_path)
    run_dir = _make_run(tmp_path)
    subprocess.run(["git", "init", "-q", str(root)], check=True)
    subprocess.run(
        ["git", "-C", str(root), "remote", "add", "origin", "https://example.org/recipes.git"],
        check=True,
    )
    monkeypatch.chdir(tmp_path)

    folder = importer.import_run(run_dir, root)

    assert folder.name == "001-2026-11-15-baseline"
    profile = yaml.safe_load((folder / "profile.yaml").read_text())
    assert profile["id"] == "Qwen3.8-27B / EXL3"
    assert profile["hardware"]["memory"]["architecture"] == "discrete"
    assert profile["hardware"]["memory"]["dedicated_vram_gib"] == 16
    assert profile["hardware"]["memory"]["system_ram_gib"] == 59
    assert profile["os"]["version"] == "26.10"
    assert profile["software"]["harness"] == importer.HARNESS
    assert profile["software"]["harness_version"] == "https://example.org/recipes/commit/abc123def"
    assert profile["software"]["engine_version"] == "1.6.6"
    assert profile["software"]["rocm_version"] == "7.1.0"
    assert profile["software"]["base_image_tag"] == (
        "https://hub.docker.com/r/rocm/pytorch/tags?name=rocm7.10.0_ubuntu24.04_py3.12"
    )
    assert profile["software"]["server_version"].endswith(
        "/commit/2222222222222222222222222222222222222222"
    )
    assert profile["model"]["repository"] == "https://huggingface.co/ExaAI/Qwen3.8-27B-EXL3"
    assert profile["model"]["draft_quantization"] == "--quant q8_0"
    settings = profile["settings"]
    assert settings["sampling"] is None
    assert settings["serving"]["context_length_tokens"] == 65536
    assert settings["serving"]["cache_capacity"] == 65536
    assert settings["serving"]["vision"] == "cpu"
    assert settings["thinking"]["control"] == "chat_template_kwargs.enable_thinking=false"
    assert settings["requests"]["token_counting"] == "/v1/token/encode"
    configuration = (folder / "configuration.md").read_text()
    assert "## Serving" in configuration
    assert "## Sampling" in configuration
    assert (folder / "results.json").is_file()
    summary = (folder / "summary.md").read_text()
    assert summary.startswith("# 001 · 2026-11-15 — Baseline")
    assert "| p | ok | 1 |" in summary
    index = (folder.parent / "recipe.md").read_text()
    assert "| 001 · 2026-11-15 — Baseline |" in index
    assert "(001-2026-11-15-baseline/summary.md)" in index
    assert (root / "recipes" / RECIPE / folder.name / "profile.yaml").is_file()


def test_import_uses_next_free_sequence_number(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    (root / "recipes" / RECIPE / "002-2026-11-02-coding").mkdir()
    run_dir = _make_run(tmp_path)

    folder = importer.import_run(run_dir, root)

    assert folder.name == "003-2026-11-15-baseline"


def test_import_reuses_the_identity_of_existing_experiments(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    curated = "QWEN3.8-27B / EXL3 / RX 9070-XT / 16 GB VRAM"
    first = root / "recipes" / RECIPE / "001-2026-11-14-baseline"
    first.mkdir(parents=True)
    (first / "profile.yaml").write_text(f"id: {curated}\n", encoding="utf-8")
    (first / "summary.md").write_text("# Baseline\n", encoding="utf-8")
    (first / "configuration.md").write_text("# Baseline configuration\n", encoding="utf-8")
    run_dir = _make_run(tmp_path)

    folder = importer.import_run(run_dir, root)

    profile = yaml.safe_load((folder / "profile.yaml").read_text(encoding="utf-8"))
    assert profile["id"] == "QWEN3.8-27B / EXL3"


def test_import_rejects_first_profile_when_service_first_slug_has_no_format(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    recipe_name = "strata-example-27b-unsloth-ud-iq4-xs"
    recipe = root / "recipes" / recipe_name
    recipe.mkdir()
    index = recipe / "recipe.md"
    original_index = f"## Experiments\n\n{gen.INDEX_START}\n\n{gen.INDEX_END}\n"
    index.write_text(original_index)
    facts = {**FACTS, "recipe": recipe_name, "runtime": "strata", "adapter": "strata"}
    server = {**_results()["server"], "kind": "strata", "model": "example-27b-iq4-xs"}
    run_dir = _make_run(
        tmp_path,
        {**_results(), "recipe": recipe_name, "server": server},
        _meta(recipe=recipe_name, launch_facts=facts),
    )

    with pytest.raises(ValueError, match=r"strata-example.*profile\.yaml.*recipe_folder"):
        importer.import_run(run_dir, root)

    assert list(recipe.iterdir()) == [index]
    assert index.read_text() == original_index


@pytest.mark.parametrize("changed", [False, True])
def test_import_verifies_archived_config_in_source_checkout_before_publishing(
    tmp_path: Path, changed: bool
) -> None:

    root = _make_repo(tmp_path)
    old = "qwen3.8-27b-exl3-rx-9070-xt-16-gb-vram"
    source = tmp_path / "original"
    shutil.copytree(root, source)
    old_dir = (source / "recipes" / RECIPE).rename(source / "recipes" / old)
    native = old_dir / "config/tabby.yml"
    native.write_text(native.read_text() + f"\n# /models/recipes/{old}\n")
    digest = hashlib.sha256(native.read_bytes()).hexdigest()
    facts = {**FACTS, "recipe": old, "config_sha256": {"tabby.yml": digest}}
    run = _make_run(tmp_path, {**_results(), "recipe": old}, _meta(recipe=old, launch_facts=facts))
    if changed:
        native.write_text("unexpected: changed\n")
        with pytest.raises(ValueError, match="Recorded configuration differs"):
            importer.import_run(run, root, source_checkout=source)
        assert not list((root / "recipes" / RECIPE).glob("0*"))
        return

    with pytest.raises(ValueError, match="--source-checkout"):
        importer.import_run(run, root)
    folder = importer.import_run(run, root, source_checkout=source)

    assert folder.parent == root / "recipes" / RECIPE
    assert (folder / "results.json").read_bytes() == (run / "results.json").read_bytes()
    assert not list(old_dir.glob("0*"))


def test_import_rejects_malformed_hash_record_before_publishing(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    old = "qwen3.8-27b-exl3-rx-9070-xt-16-gb-vram"
    source = tmp_path / "original"
    shutil.copytree(root / "recipes" / RECIPE, source / "recipes" / old)
    facts = {**FACTS, "recipe": old, "config_sha256": ["truncated"]}
    run = _make_run(tmp_path, {**_results(), "recipe": old}, _meta(recipe=old, launch_facts=facts))

    with pytest.raises(ValueError, match="config_sha256"):
        importer.import_run(run, root, source_checkout=source)

    assert not list((root / "recipes" / RECIPE).glob("0*"))


def test_import_keeps_experiments_together_for_custom_legacy_gpu_slug(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    name = "qwen3.8-27b-exl3-test-gpu-8-gb-vram"
    recipe = root / "recipes" / RECIPE
    recipe = recipe.rename(recipe.with_name(name))
    first = recipe / "001-2026-11-14-baseline"
    first.mkdir()
    (first / "profile.yaml").write_text("id: Qwen3.8-27B / EXL3 / Test GPU / 8 GB VRAM\n")
    (first / "summary.md").write_text("# First experiment\n")
    (first / "configuration.md").touch()
    run = _make_run(tmp_path, results={**_results(), "recipe": name}, meta=_meta(recipe=name))

    folder = importer.import_run(run, root)

    assert folder.parent == recipe
    assert yaml.safe_load((folder / "profile.yaml").read_text())["id"] == "Qwen3.8-27B / EXL3"
    assert "# Qwen3.8-27B / EXL3\n" in (folder / "configuration.md").read_text()


def test_import_suffix_extends_the_folder_name(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    run_dir = _make_run(tmp_path)

    folder = importer.import_run(run_dir, root, suffix="rerun")

    assert folder.name == "001-2026-11-15-baseline-rerun"


def test_import_rejects_an_invalid_suffix(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    run_dir = _make_run(tmp_path)

    with pytest.raises(ValueError, match="lowercase"):
        importer.import_run(run_dir, root, suffix="Bad Suffix")


def test_import_requires_results_json(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    run_dir = tmp_path / "run"
    run_dir.mkdir()

    with pytest.raises(ValueError, match=r"results\.json"):
        importer.import_run(run_dir, root)


def test_import_rejects_an_incomplete_run(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    results = _results()
    results["run"]["status"] = "failed"
    run_dir = _make_run(tmp_path, results=results)

    with pytest.raises(ValueError, match="not complete"):
        importer.import_run(run_dir, root)


def test_import_requires_an_existing_recipe(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    shutil.rmtree(root / "recipes" / RECIPE)
    run_dir = _make_run(tmp_path)

    with pytest.raises(ValueError, match="no folder"):
        importer.import_run(run_dir, root)


def test_import_uses_recipe_settings_without_launch_facts(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    meta = _meta(launch_facts=None, launch=None)
    meta["host"] = {"python": "3.13.7", "kernel": "7.0.0"}
    run_dir = _make_run(tmp_path, meta=meta)

    folder = importer.import_run(run_dir, root)

    profile = yaml.safe_load((folder / "profile.yaml").read_text())
    assert profile["hardware"]["gpu"] is None
    assert profile["software"]["running_image_id"] is None
    assert profile["software"]["host_python"] == "3.13.7"
    assert profile["os"]["kernel"] == "7.0.0"
    assert profile["settings"]["requests"]["token_counting"] == "/v1/token/encode"
    serving = profile["settings"]["serving"]
    assert serving["target_cache"] == "q4_0"
    assert serving["cache_capacity"] == serving["context_length_tokens"] == 65536


@pytest.mark.parametrize(
    "slug",
    [
        "qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs",
        "qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs-rx-9070-xt-16-gb-vram",
    ],
)
def test_experiment_identity_returns_model_and_format_for_supported_folders(slug: str) -> None:
    assert importer.experiment_identity(slug) == ("Qwen3.8-Flash-Next", "GGUF Unsloth UD IQ3 XXS")


@pytest.mark.parametrize(
    ("adapter", "context", "key", "expected"),
    [
        ("tabbyapi", 163840, "cache_capacity", 163840),
        ("strata", 131072, "gpu_resident_kv_cells", 40960),
    ],
)
def test_settings_apply_effective_cache_when_context_overridden(
    tmp_path: Path, adapter: str, context: int, key: str, expected: int
) -> None:
    root = _make_repo(tmp_path)
    recipe = root / "recipes" / RECIPE
    if adapter == "strata":
        (recipe / "config/tabby.yml").unlink()
        (recipe / "config/strata.json").write_text(
            json.dumps(
                {
                    "args": [
                        "--kv-resident",
                        "32768",
                        "--spec",
                        "4",
                        "--resident-experts",
                        "--vision",
                    ],
                    "user_args": ["--kv-resident", "40960"],
                    "vision": {"min_tokens": 1024, "max_tokens": 1024},
                }
            )
        )
    facts = {"options": {"context": context, "draft": "off", "vision": "off"}}
    settings = importer.settings_block({}, {}, facts, recipe, adapter)
    assert settings["serving"][key] == expected
    assert settings["serving"]["speculative_decoding"] is False
    assert settings["serving"]["vision"] is False
    if adapter == "strata":
        assert settings["serving"]["resident_experts"] is True
        assert settings["serving"]["max_draft_tokens"] == 0
        assert "vision_min_image_tokens" not in settings["serving"]


def test_settings_block_names_the_settings_file_when_json_is_malformed(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    recipe = root / "recipes" / RECIPE
    (recipe / "config/tabby.yml").unlink()
    (recipe / "config/strata.json").write_text("{")

    facts = {"options": {"context": 4096, "draft": "off", "vision": "off"}}
    with pytest.raises(ValueError, match=r"strata\.json"):
        importer.settings_block({}, {}, facts, recipe, "strata")


def test_build_profile_prefers_run_local_facts_over_live_logs(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    run = tmp_path / "run"
    (run / "server-logs").mkdir(parents=True)
    live = tmp_path / "live"
    live.mkdir()
    (run / "server-logs/facts.json").write_text(json.dumps({**FACTS, "recipe": RECIPE}))
    (live / "facts.json").write_text(json.dumps({"recipe": "another-model"}))
    profile = importer.build_profile(
        run,
        _results(),
        _meta(launch_facts=None, container={"logs": str(live)}),
        root / "recipes" / RECIPE,
    )
    assert profile["hardware"]["cpu"] == SYSTEM["cpu"]["model"]


@pytest.mark.parametrize("session", [False, True])
def test_profile_rejects_changed_config_before_import(tmp_path: Path, session: bool) -> None:
    root = _make_repo(tmp_path)
    recipe = root / "recipes" / RECIPE
    facts = {**FACTS, "recipe": RECIPE, "config_sha256": {"tabby.yml": "0" * 64}}
    if session:
        with pytest.raises(ValueError, match=r"tabby\.yml"):
            importer.session_profile(facts, recipe, root)
    else:
        with pytest.raises(ValueError, match=r"tabby\.yml"):
            importer.build_profile(tmp_path, _results(), _meta(launch_facts=facts), recipe)


def test_profile_rejects_facts_for_another_recipe(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    with pytest.raises(ValueError, match="another-model"):
        importer.build_profile(
            tmp_path,
            _results(),
            _meta(launch_facts={"recipe": "another-model"}),
            root / "recipes" / RECIPE,
        )


@pytest.mark.parametrize(
    ("adapter", "context", "key", "expected"),
    [
        ("tabbyapi", 163840, "cache_capacity", 163840),
        ("strata", 4096, "gpu_resident_kv_cells", None),
        ("strata", 163840, "gpu_resident_kv_cells", 32768),
    ],
)
def test_session_profile_applies_effective_cache_from_facts(
    tmp_path: Path, adapter: str, context: int, key: str, expected: int | None
) -> None:
    root = _make_repo(tmp_path)
    if adapter == "strata":
        config = root / "recipes" / RECIPE / "config"
        (config / "tabby.yml").unlink()
        args = ["--kv-resident", str(expected)] if expected is not None else []
        (config / "strata.json").write_text(json.dumps({"args": args}))
    facts = {
        **FACTS,
        "adapter": adapter,
        "options": {"context": context, "draft": "off", "vision": "off"},
    }
    profile = importer.session_profile(facts, root / "recipes" / RECIPE, root)
    if expected is None:
        assert key not in profile["settings"]["serving"]
    else:
        assert profile["settings"]["serving"][key] == expected


@pytest.mark.parametrize("filename", ["models.lock.json", "launch.json"])
def test_profile_accepts_matching_hash_then_rejects_edited_file(
    tmp_path: Path, filename: str
) -> None:

    root = _make_repo(tmp_path)
    recipe = root / "recipes" / RECIPE
    path = recipe / "config" / filename
    facts = {**FACTS, "config_sha256": {filename: hashlib.sha256(path.read_bytes()).hexdigest()}}
    importer.build_profile(tmp_path, _results(), _meta(launch_facts=facts), recipe)
    path.write_text(path.read_text() + "\n")
    with pytest.raises(ValueError, match=filename):
        importer.build_profile(tmp_path, _results(), _meta(launch_facts=facts), recipe)


def test_profile_rejects_changed_runtime_lock(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    facts = {**FACTS, "config_sha256": {"versions.lock.json": "0" * 64}}
    with pytest.raises(ValueError, match=r"versions\.lock\.json"):
        importer.session_profile(facts, root / "recipes" / RECIPE, root)


def test_build_profile_prefers_embedded_facts_over_run_local(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    (tmp_path / "server-logs").mkdir()
    (tmp_path / "server-logs/facts.json").write_text(json.dumps({"recipe": "wrong"}))
    profile = importer.build_profile(
        tmp_path, _results(), _meta(launch_facts=FACTS), root / "recipes" / RECIPE
    )
    assert profile["hardware"]["cpu"] == SYSTEM["cpu"]["model"]


@pytest.mark.parametrize("recipe", ["../outside", "/tmp/outside", "nested/recipe", ".."])
def test_import_rejects_unsafe_recipe_identifier(tmp_path: Path, recipe: str) -> None:
    root = _make_repo(tmp_path)
    document = _results()
    document["recipe"] = recipe
    run_dir = _make_run(tmp_path, results=document)
    with pytest.raises(ValueError, match="recipe identifier"):
        importer.import_run(run_dir, root)


def test_import_leaves_no_experiment_when_rendering_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_repo(tmp_path)
    run_dir = _make_run(tmp_path)
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}

    def fail(*args: object, **kwargs: object) -> None:
        raise ValueError("renderer failed")

    monkeypatch.setattr(gen, "update_summary", fail)
    with pytest.raises(ValueError, match="renderer failed"):
        importer.import_run(run_dir, root)
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    assert not list((root / "recipes" / RECIPE).glob("[0-9]*"))


def test_import_preserves_existing_destination(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_repo(tmp_path)
    run_dir = _make_run(tmp_path)
    folder = root / "recipes" / RECIPE / "001-2026-11-15-baseline"
    folder.mkdir()
    (folder / "note.txt").write_text("keep")
    monkeypatch.setattr(importer, "experiment_name", lambda *args: folder.name)

    with pytest.raises(ValueError, match="already exists"):
        importer.import_run(run_dir, root)
    assert list(folder.iterdir()) == [folder / "note.txt"]
    assert (folder / "note.txt").read_text() == "keep"


def test_import_cleans_new_folder_when_index_write_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _make_repo(tmp_path)
    run_dir = _make_run(tmp_path)
    recipe = root / "recipes" / RECIPE
    before = set(recipe.iterdir())
    index = (recipe / "recipe.md").read_text()
    write = gen.write_atomic

    def fail_index(path: Path, content: str) -> None:
        if path.name == "recipe.md":
            raise OSError("index unwritable")
        write(path, content)

    monkeypatch.setattr(gen, "write_atomic", fail_index)
    with pytest.raises(OSError, match="index unwritable"):
        importer.import_run(run_dir, root)
    assert set(recipe.iterdir()) == before
    assert (recipe / "recipe.md").read_text() == index


def test_import_rejects_recipe_symlink_outside_repository(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    recipe = root / "recipes" / RECIPE
    outside = tmp_path / "outside"
    recipe.rename(outside)
    recipe.symlink_to(outside, target_is_directory=True)
    with pytest.raises(ValueError, match="escapes"):
        importer.import_run(_make_run(tmp_path), root)


def test_import_rejects_legacy_complete_run_with_recorded_problems(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    run_dir = _make_run(tmp_path, meta=_meta(problems=["server cleanup failed"]))

    with pytest.raises(ValueError, match="run has failures"):
        importer.import_run(run_dir, root)


@pytest.mark.parametrize("is_container", [False, True])
def test_import_links_setup_only_when_recipe_has_setup(tmp_path: Path, is_container: bool) -> None:
    root = _make_repo(tmp_path)
    if is_container:
        (root / "recipes" / RECIPE / "setup.md").write_text("# Setup\n")

    folder = importer.import_run(_make_run(tmp_path), root)

    for name in ("configuration.md", "summary.md"):
        document = (folder / name).read_text()
        assert ("[Build and run](../setup.md)" in document) is is_container
        assert "[Results data](results.json)" in document


def test_build_profile_selects_display_name_by_recorded_model_id(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    recipe = root / "recipes" / RECIPE
    models = [{"name": "Other", "id": "other"}, {"name": "Model-Q4", "id": "served"}]
    (recipe / "config/pi.models.json").write_text(
        json.dumps({"providers": {"local": {"models": models}}})
    )
    results = _results()
    results["server"]["model"] = "served"
    assert importer.build_profile(tmp_path, results, _meta(), recipe)["model"]["name"] == "Model-Q4"
    results["server"]["model"] = "another"
    assert importer.build_profile(tmp_path, results, _meta(), recipe)["model"]["name"] == "another"


def test_model_block_uses_updated_label_for_matching_archived_weights(tmp_path: Path) -> None:
    root = _make_repo(tmp_path)
    recipe = root / "recipes" / RECIPE
    archived = tmp_path / "trial"
    shutil.copytree(recipe, archived)
    metadata = recipe / "config/pi.models.json"
    metadata.write_text(metadata.read_text().replace("Qwen3.8-27B EXL3", "Qwen3.8-27B-exl3-3bpw"))
    assert importer.model_block(archived, "EXL3", "m", recipe)["name"] == "Qwen3.8-27B-exl3-3bpw"
    (archived / "config/models.lock.json").write_text("{}")
    assert importer.model_block(archived, "EXL3", "m", recipe)["name"] == "Qwen3.8-27B EXL3"


@pytest.mark.parametrize(
    ("folder", "model_id", "checkpoint"),
    [
        ("tabbyapi-qwen3.8-27b-exl3", "qwen3.8-27b-exl3-3bpw", "Qwen3.8-27B-exl3-SC_3.00bpw_H4"),
        (
            "strata-qwen3.8-flash-next-ista-iq3-xxs",
            "qwen3.8-flash-next-iq3_xxs",
            "Qwen3.8-Flash-Next-GSQ-RCO-IQ3_XXS",
        ),
        (
            "strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs",
            "qwen3.8-flash-next-ud-iq3_xxs",
            "Qwen3.8-Flash-Next-UD-IQ3_XXS",
        ),
    ],
)
def test_reports_use_checkpoint_for_id_only_pi_recipe(
    folder: str, model_id: str, checkpoint: str
) -> None:
    recipe = ROOT / "recipes" / folder
    for recorded in (model_id, None):
        assert importer.model_block(recipe, "", recorded)["name"] == checkpoint
    assert importer.model_block(recipe, "", "unknown-target")["name"] == "unknown-target"

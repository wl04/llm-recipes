from pathlib import Path

import pytest

from llm_recipes.infrastructure.paths import Roots


def test_paths_use_separate_xdg_roots_without_creation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("LLM_RECIPES_HOME", "/unrelated")
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", "/installed")
    monkeypatch.delenv("LLM_RECIPES_DATA", raising=False)
    for kind in ("CONFIG", "STATE", "DATA", "CACHE"):
        monkeypatch.setenv(f"XDG_{kind}_HOME", str(tmp_path / kind))

    roots = Roots.resolve()

    assert roots.state == tmp_path / "STATE/llm-recipes"
    assert roots.data == tmp_path / "DATA/llm-recipes"
    assert roots.config == tmp_path / "CONFIG/llm-recipes"
    assert roots.cache == tmp_path / "CACHE/llm-recipes"
    assert not list(tmp_path.iterdir())


def test_paths_prefer_explicit_override_over_environment_and_configuration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = tmp_path / "config/llm-recipes"
    config.mkdir(parents=True)
    (config / "settings.toml").write_text('data = "/configured"')
    monkeypatch.setenv("LLM_RECIPES_DATA", "/environment")

    assert Roots.resolve(tmp_path / "explicit").data == tmp_path / "explicit"
    assert Roots.resolve().data == Path("/environment")

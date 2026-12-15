"""Exercise user registry updates without a Pi installation or container runtime."""

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
from pi_config import sync_recipe
from pi_json import PiDocument


def template(folder: Path, key: str = "local") -> Path:
    path = folder / f"{key}.json"
    model = {"id": "m", "compat": {"thinkingFormat": "qwen"}}
    path.write_text(json.dumps({"providers": {key: {"apiKey": "local", "models": [model]}}}))
    return path


@pytest.fixture
def agent(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("PI_CODING_AGENT_DIR", str(tmp_path / "agent"))
    monkeypatch.setenv("PATH", str(tmp_path))
    (tmp_path / "pi").touch(mode=0o700)
    return tmp_path / "agent" / "models.json"


def test_sync_skips_user_files_until_pi_and_recipe_metadata_exist(
    agent: Path, tmp_path: Path
) -> None:
    source = template(tmp_path)
    sync_recipe(tmp_path / "missing", 8000, 1234, "off")
    (tmp_path / "pi").unlink()
    sync_recipe(source, 8000, 1234, "off")
    assert not agent.parent.exists()
    agent.parent.mkdir()
    agent.write_text("old config")
    sync_recipe(source, 8000, 1234, "off")
    assert agent.read_text() == "old config"


def test_sync_refreshes_owned_fields_and_preserves_user_overrides(
    agent: Path, tmp_path: Path
) -> None:
    source = template(tmp_path)
    sync_recipe(source, 8000, 131072, "cpu")
    assert agent.stat().st_mode & 0o777 == 0o600
    config = json.loads(agent.read_text())
    provider = config["providers"]["local"]
    provider["apiKey"] = "env-name"
    model = provider["models"][0]
    model.update(name="old name", compat={"custom": True}, reasoning=False)
    agent.write_text(json.dumps(config))
    agent.chmod(0o640)
    sync_recipe(source, 9000, 262144, "off")
    provider = json.loads(agent.read_text())["providers"]["local"]
    assert provider["baseUrl"] == "http://127.0.0.1:9000/v1"
    assert provider["apiKey"] == "env-name"
    (model,) = provider["models"]
    assert model == {
        "id": "m",
        "input": ["text"],
        "contextWindow": 262144,
        "compat": {"custom": True, "thinkingFormat": "qwen"},
        "reasoning": False,
    }
    assert agent.stat().st_mode & 0o777 == 0o640
    inode = agent.stat().st_ino
    sync_recipe(source, 9000, 262144, "off")
    assert agent.stat().st_ino == inode


@pytest.mark.parametrize(
    "original",
    [
        "{",
        '{"providers":null}',
        '{"providers":{"local":{"baseUrl":"other","models":[{"id":"user"}]}}}',
    ],
)
def test_sync_preserves_file_and_identifies_conflict(
    agent: Path, tmp_path: Path, original: str
) -> None:
    agent.parent.mkdir()
    agent.write_text(original)
    with pytest.raises(ValueError, match=r"models\.json"):
        sync_recipe(template(tmp_path), 8000, 10000, "on")
    assert agent.read_text() == original


def test_sync_preserves_both_providers_during_concurrent_launches(
    agent: Path, tmp_path: Path
) -> None:
    sources = [template(tmp_path, key) for key in ("first", "second")]
    with ThreadPoolExecutor(2) as pool:
        list(pool.map(lambda path: sync_recipe(path, 8123, 131072, "off"), sources))
    assert set(json.loads(agent.read_text())["providers"]) == {"first", "second"}


def test_sync_preserves_comments_and_trailing_commas_in_existing_pi_file(
    agent: Path, tmp_path: Path
) -> None:
    agent.parent.mkdir()
    agent.write_text('{ // Pi providers\n "providers": {"user": {"apiKey":"https://example"},},\n}')
    sync_recipe(template(tmp_path), 8000, 131072, "cpu")
    result = agent.read_text()
    assert "// Pi providers" in result
    assert '"https://example"' in result
    assert '"name"' not in result
    inode = agent.stat().st_ino
    sync_recipe(template(tmp_path), 8000, 131072, "cpu")
    assert agent.stat().st_ino == inode


def test_sync_updates_nested_commented_model_in_place(agent: Path, tmp_path: Path) -> None:
    agent.parent.mkdir()
    agent.write_text(
        '{ "providers": {"local": { "models": [ { "id": "m", // keep model note\n'
        ' "input":["text",], "name":"old", }, ], }, }, }'
    )
    source = template(tmp_path)
    for mode in ("cpu", "off"):
        sync_recipe(source, 8080, 262144, mode)
        inode = agent.stat().st_ino
        sync_recipe(source, 8080, 262144, mode)
        assert agent.stat().st_ino == inode
        assert "// keep model note" in agent.read_text()
        assert '"name"' not in agent.read_text()


@pytest.mark.parametrize("entry", ['"name":"old","id":"m"', '"id":"m","name":"old","input":[]'])
def test_sync_removes_only_the_selected_models_label(
    agent: Path, tmp_path: Path, entry: str
) -> None:
    agent.parent.mkdir()
    agent.write_text(
        '{"providers":{"local":{"baseUrl":"http://127.0.0.1:8080/v1","models":[{'
        + entry
        + ',}, // keep\n {"id":"other","name":"My label"}]}}}'
    )
    sync_recipe(template(tmp_path), 8080, 8192, "off")
    text = agent.read_text()
    managed, other = PiDocument(text).data["providers"]["local"]["models"]
    assert "// keep" in text
    assert managed["id"] == "m"
    assert "name" not in managed
    assert other == {"id": "other", "name": "My label"}

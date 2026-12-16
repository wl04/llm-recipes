import runpy
import subprocess
from pathlib import Path

import pytest

SOURCE = Path(__file__).resolve().parents[3] / "src/llm_recipes/runtime_contexts/tabbyapi"


@pytest.fixture(scope="session")
def python312() -> str:
    return subprocess.check_output(
        ["uv", "python", "find", "--no-project", "--offline", "3.12"], text=True, timeout=10
    ).strip()


def test_commands_bind_private_model_name_and_openai_options(tmp_path: Path) -> None:
    commands = runpy.run_path(str(SOURCE / "commands.py"))
    model = tmp_path / "model"
    model.mkdir()
    (model / "config.json").write_text("{}")
    (model / "model.safetensors").write_bytes(b"weights")
    runtime = tmp_path / "runtime"
    runtime.mkdir()

    config = commands["config"](runtime, model, None, ["tabbyapi", "4096", "plain", "4", "My.1"])

    assert config["network"] == {
        "api_servers": ["oai"],
        "host": "0.0.0.0",
        "port": 8000,
        "disable_auth": True,
        "allowed_origins": [],
        "disable_fetch_requests": True,
    }
    main = config["model"]
    assert main["backend"] == "exllamav3"
    assert main["model_name"] == "My.1"
    folder = Path(main["model_dir"]) / main["model_name"]
    assert folder.resolve() == folder
    assert (folder / "model.safetensors").resolve() == model / "model.safetensors"
    assert main["max_seq_len"] == main["cache_size"] == 4096
    assert main["cache_mode"] == "4,4"
    assert main["max_batch_size"] == 1
    assert main["vision"] is False
    assert main["inline_model_loading"] is False
    assert config["draft_model"] == {"draft_mode": "disabled"}


def test_config_links_only_requested_draft_with_matching_cache(tmp_path: Path) -> None:
    commands = runpy.run_path(str(SOURCE / "commands.py"))
    for name in ("model", "draft", "runtime"):
        (tmp_path / name).mkdir()
    for name in ("model", "draft"):
        (tmp_path / name / "config.json").write_text("{}")
        (tmp_path / name / "model.safetensors").write_bytes(b"weights")

    config = commands["config"](
        tmp_path / "runtime",
        tmp_path / "model",
        tmp_path / "draft",
        ["tabbyapi", "8192", "draft", "6", "draft"],
    )

    draft = config["draft_model"]
    assert draft["draft_mode"] == "model"
    assert draft["draft_cache_mode"] == config["model"]["cache_mode"] == "6,6"
    folder = Path(draft["draft_model_dir"]) / draft["draft_model_name"]
    assert (folder / "config.json").resolve() == tmp_path / "draft/config.json"


def test_commands_refuse_missing_shard_before_device_probe(tmp_path: Path) -> None:
    commands = runpy.run_path(str(SOURCE / "commands.py"))
    (tmp_path / "config.json").write_text("{}")
    (tmp_path / "model.safetensors").write_bytes(b"weights")
    (tmp_path / "model.safetensors.index.json").write_text(
        '{"weight_map":{"missing":"missing.safetensors"}}'
    )

    with pytest.raises(ValueError, match="shards"):
        commands["inventory"](tmp_path)


def test_helpers_use_only_container_modules_in_isolated_python_312(
    tmp_path: Path, python312: str
) -> None:
    script = """
import runpy, sys
from pathlib import Path
root = Path(sys.argv[1])
for name in ('commands.py', 'check_image.py', 'fetch_sources.py'):
    runpy.run_path(str(root / name))
commands = runpy.run_path(str(root / 'commands.py'))
args = commands['conversion_args'](Path('/model'), Path('/output'), Path('/work'), '4')
assert args == ['-i', '/model', '-o', '/output/draft', '-w', '/work', '-b', '4', '-d', '0']
select = runpy.run_path(str(root / 'check_image.py'))['selected_index']
assert select(['gfx1100', 'gfx1201:xnack-'], 'gfx1201') == 1
for arch in ([], ['gfx1100'], ['gfx1201', 'gfx1201']):
    try:
        select(arch, 'gfx1201')
    except RuntimeError:
        continue
    raise AssertionError('accepted unbound device')
assert 'llm_recipes' not in sys.modules
"""

    subprocess.run(
        [python312, "-ISB", "-c", script, str(SOURCE)], cwd=tmp_path, check=True, timeout=10
    )

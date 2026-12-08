"""End-to-end tests for the ``session`` command over instance log directories."""

import json
import shutil
from pathlib import Path
from typing import Any

import generate_configurations as gen
import pytest
import test_baseline_import as runfixtures
import yaml
from baseline import cli, importer, report, schema

TABBY_LOG = (
    "\n".join(
        (
            "2026-11-15 09:00:01.000 | INFO     | Sampler overrides (inline): temperature 1.0, "
            "top_k 20, top_p 0.95, min_p 0, repetition_penalty 1, presence_penalty 0",
            "2026-11-15 09:00:02.000 | INFO     | #1 chat/completions (stream): "
            "1,200 prompt tokens",
            "2026-11-15 09:00:12.500 | INFO     | #1 chat/completions (stream): 512 tokens "
            "generated at 64.0 T/s · prompt 1,200 tokens, 60% cached, 480 new in 0.50 s (960 T/s) "
            "· first "
            "token 0.50 s, total 8.5 s · draft 300/400 accepted (75%)",
            "2026-11-15 09:20:00.000 | INFO     | #2 chat/completions (stream): "
            "60,000 prompt tokens",
            "2026-11-15 09:21:00.000 | INFO     | #2 chat/completions (stream): 1,024 tokens "
            "generated at 32.0 T/s · prompt 60,000 tokens, none cached, 60,000 new in 60.0 s "
            "(1,000 T/s) · first token 60.0 s, total 92.0 s",
            "2026-11-15 09:40:00.000 | INFO     | #3 chat/completions (stream): 900 prompt tokens",
            "2026-11-15 09:40:05.000 | WARNING  | #3 chat/completions: client disconnected, "
            "generation cancelled",
            "2026-11-15 09:50:00.000 | INFO     | #4 chat/completions (stream): 900 prompt tokens",
        )
    )
    + "\n"
)

STRATA_ENGINE_LOG = (
    "\n".join(
        (
            "strata serve: prompt 1000 tokens = 400 reused + 600 read in 500 ms (1200.0 tok/s), "
            "100 generated in 1000 ms (100.0 tok/s), drafts accepted 40 of 80",
            "strata serve: prompt 2000 tokens = 0 reused + 2000 read in 2000 ms (1000.0 tok/s), "
            "200 generated in 4000 ms (50.0 tok/s)",
        )
    )
    + "\n"
)
STRATA_SERVER_LOG = (
    "\n".join(
        (
            "[strata] sampling defaults from the config: temperature=1.0, top_k=20, top_p=0.95, "
            "min_p=0.0, repetition_penalty=1.0, presence_penalty=0.0",
            "[strata] done: 100 tokens in 1 s (100.0 tok/s) (stop, cancel=False), "
            "expert cache 54% hit",
            "[strata] done: 3 tokens in 1 s (3.0 tok/s) (user_cancel, cancel=True), "
            "expert cache 60%",
        )
    )
    + "\n"
)


def _facts(**overrides: Any) -> dict[str, Any]:
    facts: dict[str, Any] = {
        "started_at": "2026-11-15T08:00:00+00:00",
        "instance": "coding-session",
        "recipe": runfixtures.RECIPE,
        "runtime": "exllamav3-tabbyapi",
        "adapter": "tabbyapi",
        "engine": "exllamav3",
        "image": {"reference": "llm-recipes/exl3:probe", "image_id": "sha256:abc"},
        "options": {"port": 8080, "context": 65536, "draft": "on", "vision": "off"},
        "mounts": {},
        "config_sha256": {},
        "host": runfixtures.SYSTEM,
    }
    facts.update(overrides)
    return facts


def _log_dir(tmp_path: Path, facts: dict[str, Any] | None, *named: tuple[str, str]) -> Path:
    directory = tmp_path / "logs"
    directory.mkdir()
    for name, text in named:
        (directory / name).write_text(text)
    if facts is not None:
        (directory / "facts.json").write_text(json.dumps(facts))
    return directory


def _experiment(root: Path, name: str = "003-2026-11-15-coding-session") -> Path:
    experiment = root / "recipes" / runfixtures.RECIPE / name
    experiment.mkdir()
    (experiment / "summary.md").write_text("# Experiment\n\nHuman narrative.\n")
    (experiment / "configuration.md").write_text(
        f"# Experiment\n\n{gen.START}\n\nplaceholder\n{gen.END}\n"
    )
    return experiment


def test_session_cli_writes_results_block_and_seeds_profile(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = runfixtures._make_repo(tmp_path)
    monkeypatch.setattr(
        importer, "_repository_url", lambda _root: "https://github.com/wl04/llm-recipes"
    )
    log_dir = _log_dir(tmp_path, _facts(), ("tabbyapi.log", TABBY_LOG))
    experiment = _experiment(root)

    code = cli.main(["session", "--logs", str(log_dir), "--experiment", str(experiment)], root=root)

    assert code == 0
    document = json.loads((experiment / "session-results.json").read_text())
    schema.validate_session(document)
    assert document["engine"] == "tabbyapi"
    totals = document["totals"]
    assert totals["requests"] == 2
    assert totals["cancelled"] == 1
    assert totals["unclosed_requests"] == 1
    assert totals["generated_tokens"] == 1536
    summary = (experiment / "summary.md").read_text()
    assert report.SESSION_START in summary
    assert "Human narrative." in summary
    assert "### Session activity" in summary
    profile = yaml.safe_load((experiment / "profile.yaml").read_text())
    assert profile["id"] == "Qwen3.8-27B / EXL3"
    assert profile["settings"]["sampling"]["top_p"] == 0.95
    assert profile["settings"]["serving"]["context_length_tokens"] == 65536
    assert profile["software"]["python"] == "3.12.3"
    out = capsys.readouterr().out
    assert "coding-session" in out
    assert "completions" in out


def test_session_cli_keeps_existing_profile_and_replaces_block(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = runfixtures._make_repo(tmp_path)
    monkeypatch.setattr(importer, "_repository_url", lambda _root: None)
    log_dir = _log_dir(tmp_path, _facts(), ("tabbyapi.log", TABBY_LOG))
    experiment = _experiment(root)
    (experiment / "profile.yaml").write_text(
        "id: Qwen3.8-27B / EXL3 / RX 9070 XT / 16 GB VRAM\n# keep me\n"
    )

    code = cli.main(["session", "--logs", str(log_dir), "--experiment", str(experiment)], root=root)

    assert code == 0
    assert (
        experiment / "profile.yaml"
    ).read_text() == "id: Qwen3.8-27B / EXL3 / RX 9070 XT / 16 GB VRAM\n# keep me\n"
    assert (experiment / "summary.md").read_text().count(report.SESSION_START) == 1


@pytest.mark.parametrize(
    ("overrides", "message"),
    [
        ({"recipe": "another-recipe"}, "Facts describe recipe"),
        ({"config_sha256": {"launch.json": "0" * 64}}, "Recorded configuration differs"),
    ],
)
def test_session_update_preserves_published_files_when_launch_facts_conflict(
    tmp_path: Path, overrides: dict[str, Any], message: str, capsys: pytest.CaptureFixture[str]
) -> None:
    root = runfixtures._make_repo(tmp_path)
    log_dir = _log_dir(tmp_path, _facts(), ("tabbyapi.log", TABBY_LOG))
    experiment = _experiment(root)
    cli.session_run(log_dir, root, experiment=experiment)
    before = {path: path.read_bytes() for path in experiment.parent.rglob("*") if path.is_file()}
    (log_dir / "facts.json").write_text(json.dumps(_facts(**overrides)))

    code = cli.main(["session", "--logs", str(log_dir), "--experiment", str(experiment)], root=root)

    assert code != 0
    assert message in capsys.readouterr().err
    assert {
        path: path.read_bytes() for path in experiment.parent.rglob("*") if path.is_file()
    } == before


def test_session_cli_prints_document_without_experiment(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir = _log_dir(tmp_path, _facts(), ("tabbyapi.log", TABBY_LOG))

    code = cli.main(["session", "--logs", str(log_dir)], root=tmp_path)

    assert code == 0
    document = json.loads(capsys.readouterr().out)
    schema.validate_session(document)
    assert document["totals"]["requests"] == 2


def test_session_cli_detects_strata_by_instance_name(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "data"))
    log_dir = _log_dir(
        tmp_path, None, ("engine.log", STRATA_ENGINE_LOG), ("server.log", STRATA_SERVER_LOG)
    )
    (tmp_path / "data" / "logs").mkdir(parents=True)
    log_dir.rename(tmp_path / "data" / "logs" / "coding-x")

    code = cli.main(["session", "coding-x"], root=tmp_path)

    assert code == 0
    document = json.loads(capsys.readouterr().out)
    assert document["engine"] == "strata"
    assert document["totals"]["requests"] == 2
    assert document["totals"]["cancelled"] == 1
    assert document["totals"]["unclosed_requests"] is None
    assert document["availability"]["timestamps"] is False


def test_session_cli_rejects_window_without_timestamps(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    log_dir = _log_dir(tmp_path, {"adapter": "strata"}, ("engine.log", STRATA_ENGINE_LOG))

    code = cli.main(
        ["session", "--logs", str(log_dir), "--since", "2026-11-15T09:00"], root=tmp_path
    )

    assert code != 0
    assert "no timestamps" in capsys.readouterr().err


def test_session_cli_requires_instance_or_logs(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    code = cli.main(["session"], root=tmp_path)

    assert code != 0
    assert "instance name or --logs" in capsys.readouterr().err


LMSTUDIO_LOG = """\
[2026-11-15 00:44:39][DEBUG] Received request: POST to /v1/chat/completions with body {
  "model": "qwen3.8-27b-gsq-rco",
  "temperature": 0.6,
  "top_k": 20,
  "top_p": 0.95,
  "min_p": 0,
  "repetition_penalty": 1,
  "presence_penalty": 0
}
[2026-11-15 00:44:42][DEBUG] 2.24.841.586 I slot print_timing: id  0 | task 27 | prompt eval time =     275.45 ms /   500 tokens (    0.55 ms per token,  1815.00 tokens per second)
2.24.841.588 I slot print_timing: id  0 | task 27 |        eval time =    2191.61 ms /     8 tokens (  273.95 ms per token,     3.65 tokens per second)
2.24.841.592 I slot print_timing: id  0 | task 27 | draft acceptance = 1.00000 (    5 accepted /     5 generated), mean len =  3.50
2.24.841.615 I slot      release: id  0 | task 27 | stop processing: n_tokens = 508, truncated = 0
[2026-11-15 00:50:01][DEBUG] 5.10.000.100 I slot print_timing: id  0 | task 31 | prompt eval time =     100.00 ms / 30000 tokens (    0.00 ms per token, 300000.00 tokens per second)
5.10.000.101 I slot print_timing: id  0 | task 31 |        eval time =     200.00 ms /    20 tokens (   10.00 ms per token,   100.00 tokens per second)
5.10.000.103 I slot      release: id  0 | task 31 | stop processing: n_tokens = 30020, truncated = 0
"""


def test_session_cli_detects_lm_studio_by_rotated_file_names(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = runfixtures._make_repo(tmp_path)
    monkeypatch.setattr(
        importer, "_repository_url", lambda _root: "https://github.com/wl04/llm-recipes"
    )
    log_dir = tmp_path / "server-logs" / "2026-11"
    log_dir.mkdir(parents=True)
    (log_dir / "2026-11-15.1.log").write_text(LMSTUDIO_LOG)
    experiment = _experiment(root)

    code = cli.main(
        ["session", "--logs", str(tmp_path / "server-logs"), "--experiment", str(experiment)],
        root=root,
    )

    assert code == 0
    document = json.loads((experiment / "session-results.json").read_text())
    schema.validate_session(document)
    assert document["engine"] == "lm-studio"
    assert document["log_files"] == ["2026-11/2026-11-15.1.log"]
    totals = document["totals"]
    assert totals["requests"] == 2
    assert totals["unclosed_requests"] is None
    assert totals["drafts_accepted"] == 5
    assert totals["context_buckets"][1]["requests"] == 1  # the 30,000-token prompt
    profile = yaml.safe_load((experiment / "profile.yaml").read_text())
    assert profile["settings"]["sampling"]["temperature"] == 0.6


def test_session_create_verifies_original_recipe_and_publishes_in_canonical_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = runfixtures._make_repo(tmp_path)
    source = tmp_path / "original"
    old = f"{runfixtures.RECIPE}-rx-9070-xt-16-gb-vram"
    shutil.copytree(root / "recipes" / runfixtures.RECIPE, source / "recipes" / old)
    logs = tmp_path / "data/logs" / old
    logs.mkdir(parents=True)
    (logs / "tabbyapi.log").write_text(TABBY_LOG)
    (logs / "facts.json").write_text(json.dumps(_facts(recipe=old)))
    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "data"))

    argv = ["session", old, "--create", "coding", "--source-checkout", str(source)]
    assert cli.main(argv, root=root) == 0

    folder = root / "recipes" / runfixtures.RECIPE / "001-2026-11-15-coding"
    assert (folder / "session-results.json").is_file()
    assert "recipe_folder" not in yaml.safe_load((folder / "profile.yaml").read_text())


@pytest.mark.parametrize("instance", [runfixtures.RECIPE, "coding"])
@pytest.mark.parametrize("has_setup", [False, True])
def test_session_create_builds_the_experiment_from_templates(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    instance: str,
    has_setup: bool,
) -> None:
    root = runfixtures._make_repo(tmp_path)
    if has_setup:
        (root / "recipes" / runfixtures.RECIPE / "setup.md").write_text("# Setup\n")
    monkeypatch.setattr(importer, "_repository_url", lambda _root: None)
    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "data"))
    logs = tmp_path / "data" / "logs" / instance
    logs.mkdir(parents=True)
    (logs / "tabbyapi.log").write_text(TABBY_LOG)
    (logs / "facts.json").write_text(json.dumps(_facts(instance=instance)))

    code = cli.main(["session", instance, "--create", "coding-session"], root=root)

    assert code == 0
    experiment = root / "recipes" / runfixtures.RECIPE / "001-2026-11-15-coding-session"
    assert (experiment / "session-results.json").is_file()
    assert (experiment / "profile.yaml").is_file()
    summary = (experiment / "summary.md").read_text()
    footer = summary.rstrip().splitlines()[-1]
    assert ("[Build and run](../setup.md)" in footer) is has_setup
    assert summary.startswith("# 001 · 2026-11-15 — Coding session\n")
    assert "Workload / variant" not in summary
    assert "## Statistics" not in summary
    assert "## Workload" in summary
    assert report.SESSION_START in summary
    assert summary.index(report.SESSION_START) < summary.index("[Recipe](../recipe.md)")
    configuration = (experiment / "configuration.md").read_text()
    assert gen.START in configuration
    assert "Qwen3.8-27B" in configuration
    assert "coding-session" in capsys.readouterr().out


def test_session_create_rejects_invalid_arguments(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    root = runfixtures._make_repo(tmp_path)
    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "data"))
    log_dir = _log_dir(tmp_path, None, ("tabbyapi.log", TABBY_LOG))

    assert cli.main(["session", runfixtures.RECIPE, "--create", "Bad Name"], root=root) != 0
    assert "lowercase-hyphen" in capsys.readouterr().err
    assert cli.main(["session", "--logs", str(log_dir), "--create", "coding"], root=root) != 0
    assert "instance" in capsys.readouterr().err


@pytest.mark.parametrize("recorded_recipe", [None, "no-such-recipe", "../outside"])
def test_session_create_leaves_recipes_unchanged_when_recorded_recipe_is_unusable(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    recorded_recipe: str | None,
) -> None:
    root = runfixtures._make_repo(tmp_path)
    data = tmp_path / "data"
    monkeypatch.setenv("LLM_RECIPES_HOME", str(data))
    logs = data / "logs" / runfixtures.RECIPE
    logs.mkdir(parents=True)
    (logs / "tabbyapi.log").write_text(TABBY_LOG)
    (logs / "facts.json").write_text(json.dumps(_facts(recipe=recorded_recipe)))
    recipes = root / "recipes"
    before = sorted(recipes.rglob("*"))

    code = cli.main(["session", runfixtures.RECIPE, "--create", "coding"], root=root)

    assert code != 0
    assert (recorded_recipe or "recipe identifier") in capsys.readouterr().err
    assert sorted(recipes.rglob("*")) == before


def test_session_preserves_existing_files_when_facts_missing(tmp_path: Path) -> None:
    root = runfixtures._make_repo(tmp_path)
    experiment = _experiment(root)
    logs = _log_dir(tmp_path, None, ("tabbyapi.log", TABBY_LOG))
    before = {p.name: p.read_bytes() for p in experiment.iterdir()}

    with pytest.raises(ValueError, match=r"facts\.json"):
        cli.session_run(logs, root, experiment=experiment)
    assert {p.name: p.read_bytes() for p in experiment.iterdir()} == before


def test_session_create_leaves_no_folder_when_logs_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = runfixtures._make_repo(tmp_path)
    monkeypatch.setenv("LLM_RECIPES_HOME", str(tmp_path / "data"))
    recipe = root / "recipes" / runfixtures.RECIPE
    before = set(recipe.iterdir())

    assert cli.main(["session", runfixtures.RECIPE, "--create", "coding"], root=root) != 0
    assert set(recipe.iterdir()) == before


@pytest.mark.parametrize("failure", ["profile", "renderer", "markers"])
def test_session_validates_all_replacements_before_writing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = runfixtures._make_repo(tmp_path)
    experiment = _experiment(root)
    logs = _log_dir(tmp_path, _facts(), ("tabbyapi.log", TABBY_LOG))
    if failure == "profile":
        (experiment / "profile.yaml").write_text("id: invalid\n")
    elif failure == "markers":
        (experiment / "summary.md").write_text(report.SESSION_START)
    else:

        def fail(*args: object) -> str:
            raise ValueError("renderer failed")

        monkeypatch.setattr(report, "render_session", fail)
    before = {p.name: p.read_bytes() for p in experiment.iterdir()}

    with pytest.raises(ValueError, match=r"Profile id|renderer failed|session block"):
        cli.session_run(logs, root, experiment=experiment)
    assert {p.name: p.read_bytes() for p in experiment.iterdir()} == before
    assert not list(experiment.parent.glob(".report-*"))


def test_session_rejects_experiment_outside_repository(tmp_path: Path) -> None:
    root = runfixtures._make_repo(tmp_path)
    outside = tmp_path / runfixtures.RECIPE / "001-2026-11-15-coding"
    outside.mkdir(parents=True)
    (outside / "summary.md").write_text("keep")
    logs = _log_dir(tmp_path, _facts(), ("tabbyapi.log", TABBY_LOG))

    with pytest.raises(ValueError, match="not a repository experiment"):
        cli.session_run(logs, root, experiment=outside)
    assert (outside / "summary.md").read_text() == "keep"


@pytest.mark.parametrize("failure", ["facts", "renderer"])
def test_session_create_cleans_staging_when_preparation_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failure: str
) -> None:
    root = runfixtures._make_repo(tmp_path)
    recipe = root / "recipes" / runfixtures.RECIPE
    logs = _log_dir(tmp_path, None if failure == "facts" else _facts(), ("tabbyapi.log", TABBY_LOG))
    if failure == "renderer":

        def fail(*args: object) -> str:
            raise ValueError("renderer failed")

        monkeypatch.setattr(report, "render_session", fail)
    before = set(recipe.iterdir())

    with pytest.raises(ValueError, match=r"facts\.json|renderer failed"):
        cli.create_session_report(root, runfixtures.RECIPE, "coding", logs)
    assert set(recipe.iterdir()) == before

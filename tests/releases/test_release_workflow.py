"""Check the manual workflow and the trust boundaries of its entry point."""

import hashlib
import os
import re
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import launcher_release as release
from scripts import release_workflow as workflow
from tests.releases.test_draft import SHA as MAIN_SHA
from tests.releases.test_draft import Repository

ROOT = Path(__file__).resolve().parents[2]
SHA = "b" * 40


@pytest.fixture
def dispatch() -> dict[str, str]:
    return {
        "GITHUB_REPOSITORY": "wl04/llm-recipes",
        "GITHUB_REPOSITORY_ID": "1444388212",
        "GITHUB_ACTOR_ID": "30796494",
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_RUN_ID": "57",
        "GITHUB_SHA": SHA,
        "LAUNCHER_VERSION": "0.2.0a1",
    }


@pytest.mark.parametrize(
    ("field", "unexpected"),
    [
        ("GITHUB_REF", "refs/heads/feature"),
        ("GITHUB_REF_PROTECTED", "false"),
        ("GITHUB_REPOSITORY", "fork/llm-recipes"),
        ("GITHUB_REPOSITORY_ID", "1"),
        ("GITHUB_ACTOR_ID", "1"),
        ("GITHUB_EVENT_NAME", "pull_request"),
        ("GITHUB_RUN_ATTEMPT", "2"),
        ("GITHUB_SHA", "b" * 39),
        ("GITHUB_SHA", "a" * 40),
    ],
)
def test_dispatch_refuses_untrusted_context_before_build(
    dispatch: dict[str, str], field: str, unexpected: str
) -> None:
    dispatch[field] = unexpected

    with pytest.raises(release.Refused):
        workflow.selection(dispatch, SHA)


def test_dispatch_selects_exact_checkout_on_protected_main(dispatch: dict[str, str]) -> None:
    assert workflow.selection(dispatch, SHA) == release.Candidate(SHA, "0.2.0a1", 57)


def test_workflow_limits_privileges_to_manual_jobs_with_pinned_actions() -> None:
    source = (ROOT / ".github/workflows/release.yml").read_text()
    trigger, jobs = source.split("\njobs:\n")
    prepare, after = jobs.split("\n  attest:\n")
    attest, draft = after.split("\n  draft:\n")

    assert "on:\n  workflow_dispatch:" in trigger
    assert "default: false" in trigger
    assert "permissions: {}" in trigger
    assert "cancel-in-progress: false" in trigger
    assert not re.search(r"^  (push|pull_request.*|workflow_run|release):", trigger, re.M)
    assert "write" not in prepare
    assert "needs: prepare" in attest
    assert "if: inputs.draft" in attest
    assert "attestations: write" in attest
    assert "contents: write" not in attest
    assert "needs: [prepare, attest]" in draft
    assert "environment: launcher-draft" in draft
    assert "contents: write" in draft
    assert "id-token:" not in draft
    assert "uv " not in draft
    assert "pip install" not in draft
    assert jobs.count("persist-credentials: false") == jobs.count("uses: actions/checkout@")
    actions = re.findall(r"uses: (\S+)", source)
    assert {item.split("@")[0] for item in actions} == {
        "actions/checkout",
        "actions/setup-python",
        "actions/upload-artifact",
        "actions/download-artifact",
        "actions/attest",
    }
    assert all(re.fullmatch(r"actions/[a-z-]+@[a-f0-9]{40}", item) for item in actions)


def test_prepare_records_verified_digest_without_github_writes_in_dry_run(
    dispatch: dict[str, str], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    repo = Repository()
    monkeypatch.chdir(tmp_path)
    Path("pyproject.toml").write_text('[project]\nversion = "0.2.0a1"\n')
    for name, value in dispatch.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setenv("GITHUB_SHA", MAIN_SHA)
    monkeypatch.setenv("REQUEST_DRAFT", "false")
    monkeypatch.setenv("GH_TOKEN", "mock")
    monkeypatch.setenv("RUNNER_TEMP", str(tmp_path))
    monkeypatch.setenv("GITHUB_OUTPUT", str(tmp_path / "output"))
    monkeypatch.setenv("GITHUB_STEP_SUMMARY", str(tmp_path / "summary"))
    monkeypatch.setattr(sys, "argv", ["release_workflow", "prepare"])
    monkeypatch.setattr(subprocess, "check_output", lambda *a, **kw: MAIN_SHA)
    monkeypatch.setattr(workflow, "GitHub", lambda token: repo)

    def build(candidate: release.Candidate, directory: Path, ci: int) -> str:
        assert "GH_TOKEN" not in os.environ
        wheel, source, _ = candidate.filenames
        files = {wheel: b"wheel", source: b"source", "release.json": b"manifest"}
        return release.stage(candidate, directory, files, ci)

    monkeypatch.setattr(workflow, "prepare", build)
    workflow.main()

    digest = hashlib.sha256(Path("candidate/SHA256SUMS").read_bytes()).hexdigest()
    assert Path("output").read_text() == f"checksums={digest}\n"
    assert digest in Path("summary").read_text()
    assert MAIN_SHA in Path("summary").read_text()
    assert not repo.posts

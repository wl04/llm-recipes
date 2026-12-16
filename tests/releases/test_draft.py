"""Exercise the release boundary against an in-memory GitHub repository."""

import hashlib
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from zipfile import ZipFile

import pytest

from scripts import launcher_release as release

SHA = "a" * 40
VERSION = "0.2.0a1"
TAG = "v0.2.0a1"
WHEEL = "llm_recipes-0.2.0a1-py3-none-any.whl"
SDIST = "llm_recipes-0.2.0a1.tar.gz"
KIT = "llm-recipes-0.2.0a1-offline.zip"


class Repository:
    def __init__(self) -> None:
        self.posts: list[tuple[str, object]] = []
        self.tags: list[dict[str, str]] = []
        self.releases: list[dict[str, object]] = []
        self.assets: list[dict[str, object]] = []
        self.rules: dict[str, object] = {
            "target": "tag",
            "enforcement": "active",
            "bypass_actors": [],
            "conditions": {
                "ref_name": {"include": ["refs/tags/v[0-9]*.[0-9]*.[0-9]*"], "exclude": []}
            },
            "rules": [{"type": "update"}, {"type": "deletion"}],
        }
        run = {
            "id": 12,
            "event": "push",
            "path": ".github/workflows/check.yml",
            "head_branch": "main",
            "head_sha": SHA,
            "status": "completed",
            "conclusion": "success",
            "check_suite_id": 45,
        }
        self.check: dict[str, object] = {
            "name": "checks",
            "head_sha": SHA,
            "status": "completed",
            "conclusion": "success",
            "app": {"id": 15368},
            "check_suite": {"id": 45},
        }
        self.responses: dict[str, object] = {
            "environments/launcher-draft": {
                "deployment_branch_policy": {"protected_branches": True},
                "protection_rules": [
                    {
                        "type": "required_reviewers",
                        "prevent_self_review": False,
                        "reviewers": [{"type": "User", "reviewer": {"id": 30796494}}],
                    }
                ],
            },
            "git/ref/heads/main": {"object": {"sha": SHA}},
            "rules/branches/main": [
                {
                    "type": "required_status_checks",
                    "parameters": {
                        "strict_required_status_checks_policy": True,
                        "required_status_checks": [{"context": "checks", "integration_id": 15368}],
                    },
                }
            ],
            "actions/workflows/check.yml/runs": {"workflow_runs": [run]},
            f"commits/{SHA}/check-runs": {"check_runs": [self.check]},
            "tags": self.tags,
            "releases": self.releases,
            "rulesets": [{"name": "Launcher tags", "id": 23}],
            "rulesets/23": self.rules,
            "actions/runs/42/approvals": [
                {
                    "environments": [{"name": "launcher-draft"}],
                    "user": {"id": 30796494},
                    "state": "approved",
                }
            ],
        }

    def get(self, path: str) -> object:
        url = urlsplit(path)
        query = parse_qs(url.query)
        if url.path.endswith("/check-runs"):
            assert query == {"check_name": ["checks"], "filter": ["latest"]}
        elif url.path.endswith("/runs"):
            assert query["event"] == ["push"]
            assert query["branch"] == ["main"]
            assert query["head_sha"] == [SHA]
        return self.responses[url.path]

    def post(self, path: str, body: dict[str, object] | bytes) -> dict[str, object]:
        self.posts.append((path, body))
        if isinstance(body, bytes):
            assert path.startswith("releases/81/assets?name=")
            asset: dict[str, object] = {
                "state": "uploaded",
                "name": path.split("=")[1],
                "digest": "sha256:" + hashlib.sha256(body).hexdigest(),
            }
            self.assets.append(asset)
            return asset
        if path == "git/refs":
            assert body == {"ref": "refs/tags/" + TAG, "sha": SHA}
            self.tags.append({"name": TAG})
            ref = {"ref": body["ref"], "object": {"sha": SHA, "type": "commit"}}
            self.responses[f"git/ref/tags/{TAG}"] = ref
            return ref
        assert path == "releases"
        draft = {**body, "id": 81, "assets": self.assets}
        self.releases.append(draft)
        self.responses["releases/81"] = draft
        return draft


@pytest.fixture
def candidate() -> release.Candidate:
    return release.Candidate(SHA, VERSION, 42)


@pytest.fixture
def staged(candidate: release.Candidate, tmp_path: Path) -> tuple[Path, str]:
    files = {WHEEL: b"wheel", SDIST: b"source", "release.json": b"manifest"}
    directory = tmp_path / "assets"
    digest = release.stage(candidate, directory, files, 12)
    return directory, digest


@pytest.mark.parametrize(
    "version",
    [
        "0.2.0.dev0",
        "0.2",
        "v0.2.0",
        "0.2.0a0",
        "00.2.0",
        "0.2.0a01",
        "0.2.0.post1",
        "0.2.0+local",
        "0.2.0\n",
    ],
)
def test_candidate_refuses_non_release_version_before_dispatch(version: str) -> None:
    with pytest.raises(release.Refused):
        release.Candidate(SHA, version, 42)


@pytest.mark.parametrize(
    ("version", "preview"),
    [("1.2.3a1", True), ("1.2.3b2", True), ("1.2.3rc1", True), ("1.2.3", False)],
)
def test_candidate_identifies_channel_for_canonical_versions(version: str, preview: bool) -> None:
    assert release.Candidate(SHA, version, 42).preview is preview


@pytest.mark.parametrize(
    "change",
    [
        "commit",
        "version",
        "required",
        "run",
        "missing",
        "wrong-app",
        "wrong-suite",
        "failed",
        "cancelled",
        "pending",
        "older",
    ],
)
def test_preflight_refuses_unapproved_source_or_ci(
    candidate: release.Candidate, change: str
) -> None:
    repo = Repository()
    version = VERSION
    match change:
        case "commit":
            repo.responses["git/ref/heads/main"] = {"object": {"sha": "c" * 40}}
        case "version":
            version = "0.2.0"
        case "required":
            repo.responses["rules/branches/main"] = []
        case "run":
            repo.responses["actions/workflows/check.yml/runs"] = {"workflow_runs": []}
        case "missing":
            repo.responses[f"commits/{SHA}/check-runs"] = {"check_runs": []}
        case "wrong-app":
            repo.check["app"] = {"id": 1}
        case "wrong-suite":
            repo.check["check_suite"] = {"id": 99}
        case "older":
            repo.tags.append({"name": "v0.2.0rc1"})
        case _:
            repo.check["conclusion"] = change

    with pytest.raises(release.Refused):
        release.preflight(repo, candidate, version)
    assert not repo.posts


def test_dry_run_preserves_kit_and_avoids_writes_with_eligible_source(
    candidate: release.Candidate,
    staged: tuple[Path, str],
) -> None:
    repo = Repository()
    repo.tags.extend([{"name": "legacy-final"}, {"name": "strata-v0.2.28"}])
    directory, digest = staged

    assert release.preflight(repo, candidate, VERSION) == 12
    assets = release.verify(candidate, directory, digest, 12)

    assert set(assets) == {WHEEL, SDIST, KIT, "SHA256SUMS", "release-notes.md"}
    assert hashlib.sha256(assets["SHA256SUMS"]).hexdigest() == digest
    assert SHA.encode() in assets["release-notes.md"]
    assert hashlib.sha256(b"manifest").hexdigest().encode() in assets["release-notes.md"]
    with ZipFile(directory / KIT) as kit:
        assert set(kit.namelist()) == {WHEEL, SDIST, "release.json"}
        assert kit.read(WHEEL) == assets[WHEEL] == b"wheel"
        assert kit.read(SDIST) == assets[SDIST] == b"source"
    assert not repo.posts


@pytest.mark.parametrize("fault", ["extra", "corrupt", "digest", "interrupted", "link", "ci"])
def test_verify_refuses_incomplete_or_changed_handoff(
    candidate: release.Candidate,
    staged: tuple[Path, str],
    fault: str,
) -> None:
    directory, digest = staged
    match fault:
        case "extra":
            (directory / "extra").touch()
        case "corrupt":
            (directory / KIT).write_bytes(b"changed")
        case "digest":
            digest = "0" * 64
        case "interrupted":
            (directory / SDIST).unlink()
        case "link":
            (directory / WHEEL).rename(directory.parent / "other")
            (directory / WHEEL).symlink_to(directory.parent / "other")

    with pytest.raises(release.Refused):
        release.verify(candidate, directory, digest, 99 if fault == "ci" else 12)


@pytest.mark.parametrize(
    "fault",
    [
        "tag",
        "draft",
        "published",
        "approval",
        "protection",
        "bypass",
        "deletion",
        "overbroad",
        "excluded",
        "hash",
    ],
)
def test_draft_refuses_conflicts_before_any_writes(
    candidate: release.Candidate,
    staged: tuple[Path, str],
    fault: str,
) -> None:
    repo = Repository()
    directory, digest = staged
    match fault:
        case "tag":
            repo.tags.append({"name": TAG})
        case "draft" | "published":
            repo.releases.append({"tag_name": TAG, "draft": fault == "draft"})
        case "approval":
            repo.responses["actions/runs/42/approvals"] = []
        case "protection":
            repo.rules["enforcement"] = "disabled"
        case "bypass":
            repo.rules["bypass_actors"] = [{"actor_type": "RepositoryRole"}]
        case "deletion":
            repo.rules["rules"] = [{"type": "update"}]
        case "overbroad" | "excluded":
            repo.rules["conditions"] = {
                "ref_name": {
                    "include": ["refs/tags/*"],
                    "exclude": [TAG] if fault == "excluded" else [],
                }
            }
        case "hash":
            (directory / WHEEL).write_bytes(b"bad")

    with pytest.raises(release.Refused):
        release.draft(repo, candidate, VERSION, directory, digest)
    assert not repo.posts


def test_draft_attaches_verified_assets_once_after_approval(
    candidate: release.Candidate,
    staged: tuple[Path, str],
) -> None:
    repo = Repository()

    release.draft(repo, candidate, VERSION, *staged)

    assert len(repo.releases) == 1
    draft = repo.releases[0]
    assert draft["draft"] is True
    assert draft["prerelease"] is True
    assert draft["make_latest"] == "false"
    assert draft["target_commitish"] == SHA
    assert draft["tag_name"] == TAG
    assert len(repo.posts) == 7
    with pytest.raises(release.Refused):
        release.draft(repo, candidate, VERSION, *staged)
    assert len(repo.posts) == 7


def test_draft_rejects_retry_after_interrupted_upload(
    candidate: release.Candidate,
    staged: tuple[Path, str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = Repository()
    post = repo.post

    def interrupt(path: str, body: dict[str, object] | bytes) -> dict[str, object]:
        if isinstance(body, bytes):
            raise TimeoutError
        return post(path, body)

    monkeypatch.setattr(repo, "post", interrupt)
    with pytest.raises(TimeoutError):
        release.draft(repo, candidate, VERSION, *staged)
    with pytest.raises(release.Refused):
        release.draft(repo, candidate, VERSION, *staged)
    assert len(repo.posts) == 2
    assert repo.releases[0]["draft"] is True


def test_draft_refuses_unprotected_environment_even_with_review(
    candidate: release.Candidate,
    staged: tuple[Path, str],
) -> None:
    repo = Repository()
    repo.responses["environments/launcher-draft"] = {"protection_rules": []}

    with pytest.raises(release.Refused):
        release.draft(repo, candidate, VERSION, *staged)
    assert not repo.posts


def test_draft_reports_unexpected_asset_at_final_readback(
    candidate: release.Candidate,
    staged: tuple[Path, str],
) -> None:
    repo = Repository()
    repo.assets.append({"name": "other", "digest": "sha256:" + "0" * 64})

    with pytest.raises(release.Refused):
        release.draft(repo, candidate, VERSION, *staged)
    assert len(repo.releases) == 1


def test_stage_does_not_resume_interrupted_output(
    candidate: release.Candidate,
    tmp_path: Path,
) -> None:
    (tmp_path / WHEEL).write_bytes(b"partial")

    with pytest.raises(FileExistsError):
        release.stage(candidate, tmp_path, {}, 12)
    assert (tmp_path / WHEEL).read_bytes() == b"partial"


def test_draft_refuses_additional_required_context_before_writes(
    candidate: release.Candidate, staged: tuple[Path, str]
) -> None:
    repo = Repository()
    rules = repo.responses["rules/branches/main"]
    assert isinstance(rules, list)
    rules.append(
        {
            "type": "required_status_checks",
            "parameters": {"required_status_checks": [{"context": "other"}]},
        }
    )

    with pytest.raises(release.Refused):
        release.draft(repo, candidate, VERSION, *staged)
    assert not repo.posts


def test_stage_rejects_corruption_before_checksum_write(
    candidate: release.Candidate, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    files = {WHEEL: b"original", SDIST: b"source", "release.json": b"manifest"}
    output = tmp_path / "assets"
    write = Path.write_bytes

    def corrupt(path: Path, raw: bytes) -> int:
        return write(path, b"modified" if path.name == WHEEL else raw)

    monkeypatch.setattr(Path, "write_bytes", corrupt)
    digest = release.stage(candidate, output, files, 12)

    with pytest.raises(release.Refused, match="digest"):
        release.verify(candidate, output, digest, 12)

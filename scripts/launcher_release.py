"""Approve only the exact main build; never publish, replace or resume a release."""

import hashlib
import re
from dataclasses import dataclass
from io import BytesIO
from pathlib import Path
from typing import Protocol
from zipfile import ZipFile, ZipInfo

REPO = "wl04/llm-recipes"
OWNER = 30796494
TAG_PATTERN = "refs/tags/v[0-9]*.[0-9]*.[0-9]*"
_NUMBER = r"(0|[1-9][0-9]*)"
_VERSION = re.compile(r"\.".join([_NUMBER] * 3) + r"(?:(a|b|rc)([1-9][0-9]*))?")
_SUMS = "SHA256SUMS"
_NOTES = "release-notes.md"

type Record = dict[str, object]


class Refused(ValueError):
    """Stop before the next external effect. Inspect remote state before recovery."""


class Repository(Protocol):
    def get(self, path: str) -> object: ...
    def post(self, path: str, body: Record | bytes) -> Record: ...


def _order(version: str) -> tuple[int, ...]:
    match = _VERSION.fullmatch(version)
    if not match or len(version) > 80:
        raise Refused("Expected a canonical final or preview version, not a development build")
    major, minor, patch, stage, number = match.groups()
    return int(major), int(minor), int(patch), ("a", "b", "rc", None).index(stage), int(number or 0)


@dataclass(frozen=True)
class Candidate:
    sha: str
    version: str
    run: int

    def __post_init__(self) -> None:
        if not re.fullmatch("[0-9a-f]{40}", self.sha) or self.run < 1:
            raise Refused("Expected a full source SHA and workflow run ID")
        _order(self.version)

    @property
    def tag(self) -> str:
        return "v" + self.version

    @property
    def preview(self) -> bool:
        return _order(self.version)[-1] > 0

    @property
    def filenames(self) -> tuple[str, str, str]:
        prefix = f"llm_recipes-{self.version}"
        return (
            f"{prefix}-py3-none-any.whl",
            f"{prefix}.tar.gz",
            f"llm-recipes-{self.version}-offline.zip",
        )


def _record(value: object) -> Record:
    if not isinstance(value, dict):
        raise Refused("Expected a GitHub object")
    return value


def _records(value: object) -> list[Record]:
    if not isinstance(value, list):
        raise Refused("Expected a GitHub list")
    return [_record(item) for item in value]


def _id(value: object) -> int:
    if type(value) is not int or value < 1:
        raise Refused("Invalid GitHub ID")
    return value


def _only(records: list[Record]) -> Record:
    if len(records) != 1:
        raise Refused("Missing or ambiguous GitHub evidence")
    return records[0]


def _required_run(repo: Repository, sha: str) -> int:
    rules = _records(repo.get("rules/branches/main"))
    rule = _only([item for item in rules if item.get("type") == "required_status_checks"])
    parameters = _record(rule.get("parameters"))
    if parameters.get("strict_required_status_checks_policy") is not True or parameters.get(
        "required_status_checks"
    ) != [{"context": "checks", "integration_id": 15368}]:
        raise Refused("Expected strict checks from GitHub Actions on main")
    runs = _record(
        repo.get(
            f"actions/workflows/check.yml/runs?branch=main&event=push&head_sha={sha}&per_page=2"
        )
    )
    run = _only(_records(runs.get("workflow_runs")))
    if not (
        run.get("path") == ".github/workflows/check.yml"
        and run.get("event") == "push"
        and run.get("head_branch") == "main"
        and run.get("head_sha") == sha
        and run.get("status") == "completed"
        and run.get("conclusion") == "success"
    ):
        raise Refused("Expected a successful main CPU gate for this commit")
    checks = _record(repo.get(f"commits/{sha}/check-runs?check_name=checks&filter=latest"))
    check = _only(_records(checks.get("check_runs")))
    if not (
        check.get("name") == "checks"
        and check.get("head_sha") == sha
        and check.get("status") == "completed"
        and check.get("conclusion") == "success"
        and _record(check.get("app")).get("id") == 15368
        and _record(check.get("check_suite")).get("id") == _id(run.get("check_suite_id"))
    ):
        raise Refused("Required aggregate did not pass in the main CPU gate")
    return _id(run.get("id"))


def preflight(repo: Repository, candidate: Candidate, project_version: str) -> int:
    """Return the successful CPU run for a new version at the current main tip."""
    head = _record(repo.get("git/ref/heads/main"))
    if (
        _record(head.get("object")).get("sha") != candidate.sha
        or candidate.version != project_version
    ):
        raise Refused("Source or package version differs from the selected candidate")
    run = _required_run(repo, candidate.sha)
    for resource, field in (("tags", "name"), ("releases", "tag_name")):
        page = 1
        while True:
            items = _records(repo.get(f"{resource}?per_page=100&page={page}"))
            for item in items:
                tag = item.get(field)
                if not isinstance(tag, str):
                    raise Refused("Invalid tag in GitHub inventory")
                if (
                    tag.startswith("v")
                    and _VERSION.fullmatch(tag[1:])
                    and (_order(tag[1:]) >= _order(candidate.version))
                ):
                    raise Refused("An equal or newer launcher tag or release already exists")
            if len(items) < 100:
                break
            page += 1
    return run


def _sha(raw: bytes) -> str:
    return hashlib.sha256(raw).hexdigest()


def _checksums(assets: dict[str, bytes]) -> bytes:
    return "".join(f"{_sha(assets[n])}  {n}\n" for n in sorted(assets) if n != _SUMS).encode()


def stage(candidate: Candidate, output: Path, kit: dict[str, bytes], ci: int) -> str:
    """Freeze the verified flat snapshot and return the checksum file's trusted digest."""
    output.mkdir(mode=0o700)
    wheel, source, archive = candidate.filenames
    packed = BytesIO()
    with ZipFile(packed, "w") as bundle:
        for name in sorted(kit):
            bundle.writestr(ZipInfo(name), kit[name])
    url = f"https://github.com/{REPO}"
    docs = f"{url}/blob/{candidate.sha}/docs"
    notes = f"""## llm-recipes {candidate.tag} ({"preview" if candidate.preview else "stable"})

Source: `{candidate.sha}` · [CPU gate]({url}/actions/runs/{ci}) ·
[Candidate]({url}/actions/runs/{candidate.run})

Linux x86-64, CPython 3.14. Before installation, verify the
[attestations and kit]({docs}/release-workflow.md#verify-downloads).
`release.json` SHA-256: `{_sha(kit["release.json"])}`

Verified package inventory, installed CLI, offline activation and simulated engine workflows.
CPU checks do not qualify real GPU operation. See the
[upgrade guide]({docs}/operator-guide.md#upgrade-rollback-and-uninstall).

**Draft:** complete changes, supported upgrade pairs, workstation evidence and limitations
against the [release notes checklist]({docs}/releases.md#release-notes-checklist).
"""
    assets = {
        wheel: kit[wheel],
        source: kit[source],
        archive: packed.getvalue(),
        _NOTES: notes.encode(),
    }
    sums = _checksums(assets)
    for name, raw in assets.items():
        (output / name).write_bytes(raw)
    (output / _SUMS).write_bytes(sums)
    return _sha(sums)


def verify(candidate: Candidate, directory: Path, digest: str, ci: int) -> dict[str, bytes]:
    """Capture the exact bytes for upload without executing any artifact code."""
    names = {*candidate.filenames, _NOTES, _SUMS}
    if directory.is_symlink() or {p.name for p in directory.iterdir()} != names:
        raise Refused("Unexpected or incomplete handoff")
    assets: dict[str, bytes] = {}
    for name in names:
        path = directory / name
        if path.is_symlink() or not path.is_file() or path.stat().st_size > 70 << 20:
            raise Refused("Expected a regular release asset")
        assets[name] = path.read_bytes()
    if _sha(assets[_SUMS]) != digest or assets[_SUMS] != _checksums(assets):
        raise Refused("Candidate digest mismatch")
    notes = assets[_NOTES].decode()
    if f"Source: `{candidate.sha}`" not in notes or any(
        f"/actions/runs/{run})" not in notes for run in (ci, candidate.run)
    ):
        raise Refused("Source or validation run changed")
    return assets


def _authorize(repo: Repository, run: int) -> None:
    reviews = _records(repo.get(f"actions/runs/{run}/approvals"))
    if not any(
        review.get("state") == "approved"
        and _record(review.get("user")).get("id") == OWNER
        and any(env.get("name") == "launcher-draft" for env in _records(review.get("environments")))
        for review in reviews
    ):
        raise Refused("Missing owner approval for this deployment")
    check_protections(repo)


def check_protections(repo: Repository) -> None:
    """Require the single-maintainer approval gate and separate tag ruleset."""
    environment = _record(repo.get("environments/launcher-draft"))
    policy = _record(environment.get("deployment_branch_policy"))
    if policy.get("protected_branches") is not True or not any(
        rule.get("type") == "required_reviewers"
        and rule.get("prevent_self_review") is False
        and any(
            user.get("type") == "User" and _record(user.get("reviewer")).get("id") == OWNER
            for user in _records(rule.get("reviewers"))
        )
        for rule in _records(environment.get("protection_rules"))
    ):
        raise Refused("Configure launcher-draft for owner approval on protected branches")
    rulesets = _records(repo.get("rulesets?per_page=100"))
    selected = _only([item for item in rulesets if item.get("name") == "Launcher tags"])
    rule = _record(repo.get(f"rulesets/{_id(selected.get('id'))}"))
    # GitHub omits bypass_actors for non-admin tokens. Audit it at setup with owner access.
    if not (
        rule.get("target") == "tag"
        and rule.get("enforcement") == "active"
        and rule.get("bypass_actors", []) == []
        and rule.get("conditions") == {"ref_name": {"include": [TAG_PATTERN], "exclude": []}}
        and {item.get("type") for item in _records(rule.get("rules"))} == {"update", "deletion"}
    ):
        raise Refused("Expected active launcher-only tag protection")


def draft(
    repo: Repository, candidate: Candidate, project_version: str, directory: Path, digest: str
) -> int:
    """Create once. A timeout or partial write requires manual inspection, never an upsert."""
    _authorize(repo, candidate.run)
    ci = preflight(repo, candidate, project_version)
    assets = verify(candidate, directory, digest, ci)
    tag = candidate.tag
    repo.post("git/refs", {"ref": f"refs/tags/{tag}", "sha": candidate.sha})
    target = _record(_record(repo.get(f"git/ref/tags/{tag}")).get("object"))
    if target.get("type") != "commit" or target.get("sha") != candidate.sha:
        raise Refused("Inspect the new tag: unexpected target")
    created = repo.post(
        "releases",
        {
            "tag_name": tag,
            "target_commitish": candidate.sha,
            "name": f"llm-recipes {tag}",
            "body": assets[_NOTES].decode(),
            "draft": True,
            "prerelease": candidate.preview,
            "make_latest": "false",
        },
    )
    release_id = _id(created.get("id"))
    for name, raw in sorted(assets.items()):
        current = _record(repo.get(f"releases/{release_id}"))
        if (
            current.get("draft") is not True
            or current.get("tag_name") != tag
            or current.get("prerelease") is not candidate.preview
        ):
            raise Refused("Draft changed; inspect before recovery")
        result = repo.post(f"releases/{release_id}/assets?name={name}", raw)
        if (
            result.get("state") != "uploaded"
            or result.get("name") != name
            or result.get("digest") != f"sha256:{_sha(raw)}"
        ):
            raise Refused("Asset upload uncertain; inspect draft")
    final = _record(repo.get(f"releases/{release_id}"))
    uploaded = _records(final.get("assets"))
    if (
        final.get("draft") is not True
        or final.get("tag_name") != tag
        or final.get("prerelease") is not candidate.preview
        or len(uploaded) != len(assets)
        or {item.get("name"): item.get("digest") for item in uploaded}
        != {name: f"sha256:{_sha(raw)}" for name, raw in assets.items()}
    ):
        raise Refused("Draft inventory changed; inspect before recovery")
    return release_id

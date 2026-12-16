"""Manual GitHub Actions entry point. Only the read-only job imports the launcher."""

import argparse
import http.client
import json
import os
import subprocess
import tomllib
from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory

from scripts import launcher_release as release


class GitHub:
    """Use fixed GitHub origins. Never redirect the token or retry an ambiguous write."""

    def __init__(self, token: str) -> None:
        self._token = token

    def _request(self, path: str, body: release.Record | bytes | None) -> object:
        upload = isinstance(body, bytes)
        host = "uploads.github.com" if upload else "api.github.com"
        headers = {
            "Accept": "application/vnd.github+json",
            "Authorization": f"Bearer {self._token}",
            "User-Agent": "llm-recipes-draft",
            "X-GitHub-Api-Version": "2026-03-10",
            "Content-Type": "application/octet-stream" if upload else "application/json",
        }
        payload = json.dumps(body).encode() if isinstance(body, dict) else body
        connection = http.client.HTTPSConnection(host, timeout=60)
        try:
            connection.request(
                "GET" if payload is None else "POST",
                f"/repos/{release.REPO}/{path}",
                payload,
                headers,
            )
            response = connection.getresponse()
            if response.status != (200 if payload is None else 201):
                raise release.Refused(f"GitHub {response.status} for {path}; inspect before retry")
            return json.loads(response.read())
        finally:
            connection.close()

    def get(self, path: str) -> object:
        return self._request(path, None)

    def post(self, path: str, body: release.Record | bytes) -> release.Record:
        result = self._request(path, body)
        if not isinstance(result, dict):
            raise release.Refused("Unconfirmed GitHub write")
        return result


def selection(env: Mapping[str, str], checkout: str) -> release.Candidate:
    """Bind the requested version to the original owner dispatch and immutable checkout."""
    required = {
        "GITHUB_REPOSITORY": release.REPO,
        "GITHUB_REPOSITORY_ID": "1444388212",
        "GITHUB_ACTOR_ID": str(release.OWNER),
        "GITHUB_REF": "refs/heads/main",
        "GITHUB_REF_PROTECTED": "true",
        "GITHUB_EVENT_NAME": "workflow_dispatch",
        "GITHUB_RUN_ATTEMPT": "1",
        "GITHUB_SHA": checkout,
    }
    if any(env.get(key) != value for key, value in required.items()):
        raise release.Refused("Expected a fresh owner dispatch on protected main")
    return release.Candidate(checkout, env["LAUNCHER_VERSION"], int(env["GITHUB_RUN_ID"]))


def prepare(candidate: release.Candidate, output: Path, ci: int) -> str:
    """Build and exercise once, then capture only authenticated files from that kit."""
    from llm_recipes.infrastructure.releases import distribution
    from scripts.check_distribution import smoke

    with TemporaryDirectory(dir=output.parent) as work:
        root = Path(work)
        digest = smoke(root)
        identity, files, _ = distribution._snapshot(root / "kit", digest)
        if identity.version != candidate.version:
            raise release.Refused("Kit version differs from the approved version")
        return release.stage(candidate, output, files, ci)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("step", choices=("prepare", "draft"))
    step = parser.parse_args().step
    if not __debug__:
        raise release.Refused("Release validation requires assertions")
    checkout = subprocess.check_output(["git", "rev-parse", "HEAD"], text=True).strip()
    candidate = selection(os.environ, checkout)
    version = tomllib.loads(Path("pyproject.toml").read_text())["project"]["version"]
    repo = GitHub(os.environ.pop("GH_TOKEN"))
    directory = Path(os.environ["RUNNER_TEMP"]) / "candidate"
    if step == "draft":
        release_id = release.draft(
            repo, candidate, version, directory, os.environ["APPROVED_CHECKSUMS"]
        )
        print(f"Created draft {release_id} for {candidate.tag}; publication is manual.")
        return

    ci = release.preflight(repo, candidate, version)
    if os.environ.get("REQUEST_DRAFT") == "true":
        release.check_protections(repo)
    digest = prepare(candidate, directory, ci)
    assets = release.verify(candidate, directory, digest, ci)
    with Path(os.environ["GITHUB_STEP_SUMMARY"]).open("a") as report:
        print(assets["release-notes.md"].decode(), file=report)
        print("### Candidate SHA-256\n\n```", file=report)
        print(assets["SHA256SUMS"].decode(), end="", file=report)
        print(f"{digest}  SHA256SUMS\n```", file=report)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as outputs:
        print(f"checksums={digest}", file=outputs)


if __name__ == "__main__":
    main()

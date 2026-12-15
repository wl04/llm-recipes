from dataclasses import replace
from pathlib import Path

import pytest

from llm_recipes.application.preparation import Target
from llm_recipes.application.profiles import Profile
from llm_recipes.domain.contracts import Problem, Reason
from tests.instances.external import External
from tests.instances.test_prepare import selected
from tests.runtimes.test_workspace import release_row, workspace


def test_compare_preserves_challenge_when_projection_requires_access(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    service = workspace(backend)
    release = release_row(service)
    challenge = Problem(Reason.INTERACTIVE, "Access required", profile.id, "Authenticate")

    def project(_profile: Profile, _release: str) -> Target:
        raise challenge

    with pytest.raises(Problem) as error:
        replace(service, project=project).compare(release)

    assert error.value is challenge
    assert backend.profiles().get(profile.id) == profile


def test_compare_reports_individual_failure_when_projection_is_denied(tmp_path: Path) -> None:
    backend, profile = selected(tmp_path, External())
    service = workspace(backend)
    release = release_row(service)

    def project(_profile: Profile, _release: str) -> Target:
        raise Problem(Reason.DENIED, "Access required")

    (comparison,) = replace(service, project=project).compare(release)

    assert comparison.profile.id == profile.id
    assert comparison.impact is None
    assert comparison.reason == "Access required"

import json
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import Mock

import pytest
from docker_endpoint import DockerEngine
from pinned_docker import BoundDocker, image_path
from runtime_build_jobs import run_runtime_build
from test_runtime_build_jobs import IMAGE_ID, DockerBuild, approval
from test_runtime_build_plan import runtime_checkout as runtime_checkout


@pytest.mark.parametrize("change", [None, "attempt", "labels", "daemon", "disposal"])
def test_candidate_device_check_runs_only_against_the_reviewed_attempt_when_current(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch, change: str | None
) -> None:
    import runtime_candidate_device as device

    scope, _, pending = approval(runtime_checkout)
    build = DockerBuild()
    result = run_runtime_build(scope, pending.identifier, run=build.run, capture=build.capture)
    assert result.attempt is not None
    expected_daemon = "cpu-fixture-daemon"
    daemon = expected_daemon
    engine = DockerEngine("unix:///tmp/test-runtime-probe.sock", interactive=False)
    labels = build.labels.copy()
    transport = Mock(spec=BoundDocker)
    transport.require.side_effect = lambda *_: json.dumps(
        {"Id": IMAGE_ID, "Config": {"Labels": labels}}
    )

    @contextmanager
    def approved(selected: DockerEngine, expected: str) -> Iterator[BoundDocker]:
        assert selected == engine
        if expected != daemon:
            raise ValueError("Docker daemon changed")
        yield transport

    monkeypatch.setattr(DockerEngine, "current", lambda *, interactive: engine)
    monkeypatch.setattr(DockerEngine, "identity", lambda _: daemon)
    monkeypatch.setattr(device, "approved_docker", approved)
    monkeypatch.setattr(device, "gpu_groups", lambda: [17])
    probe = Mock(return_value=0)
    monkeypatch.setattr(device, "run_device_probe", probe)

    review = device.review_candidate_device_check(scope, result.identifier, result.attempt)
    probe.assert_not_called()
    transport.require.assert_called_once_with("GET", f"{image_path(IMAGE_ID)}/json", 200)

    if change == "attempt":
        review = replace(review, attempt="f" * 32)
    elif change == "labels":
        labels.clear()
    elif change == "daemon":
        daemon = "other-daemon"
    elif change == "disposal":
        (result.attempt_directory(scope) / "candidate-disposal.json").touch()
        with pytest.raises(ValueError, match="disposal"):
            device.review_candidate_device_check(scope, result.identifier, result.attempt)

    if change is None:
        assert device.run_candidate_device_check(review) == 0
        probe.assert_called_once()
        assert probe.call_args.args == (transport, engine, expected_daemon, scope.prefix)
        assert probe.call_args.kwargs["image_id"] == IMAGE_ID
        assert probe.call_args.kwargs["family"] == "strata"
        assert probe.call_args.kwargs["groups"] == [17]
        assert transport.require.call_count == 2
    else:
        with pytest.raises(ValueError, match=r"attempt|daemon|disposal"):
            device.run_candidate_device_check(review)
        probe.assert_not_called()

"""Review and run a model-free device check for an existing immutable candidate."""

import os
from dataclasses import dataclass

from candidate_admission import require_candidate_admission
from docker_endpoint import DockerEngine
from launcher import gpu_groups
from lifecycle_locks import file_guard, trial_guard
from pinned_device import run_device_probe
from pinned_docker import BoundDocker, approved_docker, docker_object, image_path
from runtime_build_jobs import (
    BuildJob,
    BuildScope,
    read_successful_runtime_build,
    validate_runtime_build_image,
)
from runtime_build_plan import validate_runtime_build


@dataclass(frozen=True)
class CandidateDeviceReview:
    scope: BuildScope
    identifier: str
    attempt: str
    image_id: str
    plan_sha256: str
    family: str
    release: str
    engine: DockerEngine
    daemon: str


def _verify_image(docker: BoundDocker, job: BuildJob, image_id: str) -> None:
    response = docker.require("GET", f"{image_path(image_id)}/json", 200)
    validate_runtime_build_image(job, image_id, docker_object(response))


def review_candidate_device_check(
    scope: BuildScope, identifier: str, attempt: str
) -> CandidateDeviceReview:
    """Verify that the displayed attempt's image is available on the local daemon."""
    with trial_guard(scope.prefix, exclusive=False):
        plan, job = read_successful_runtime_build(scope, identifier)
        if job.attempt != attempt or job.image_id is None:
            raise ValueError("The build attempt changed; reopen the job")
        require_candidate_admission(scope, job)
        validate_runtime_build(plan)
        engine = DockerEngine.current(interactive=False)
        daemon = engine.identity()
        with approved_docker(engine, daemon) as docker:
            _verify_image(docker, job, job.image_id)
    return CandidateDeviceReview(
        scope,
        identifier,
        attempt,
        job.image_id,
        job.plan_sha256,
        plan.family,
        plan.release,
        engine,
        daemon,
    )


def run_candidate_device_check(review: CandidateDeviceReview) -> int:
    """Run the probe offline and without model mounts or recipe state changes."""
    scope = review.scope
    read_successful_runtime_build(scope, review.identifier)
    with (
        trial_guard(scope.prefix, exclusive=False),
        file_guard(scope.job_directory(review.identifier) / ".writer.lock", exclusive=False),
        file_guard(scope.prefix / ".install.lock", exclusive=False),
    ):
        plan, job = read_successful_runtime_build(scope, review.identifier)
        if (
            job.attempt != review.attempt
            or job.image_id != review.image_id
            or job.plan_sha256 != review.plan_sha256
            or (plan.family, plan.release) != (review.family, review.release)
        ):
            raise ValueError("The reviewed candidate attempt changed; reopen the job")
        require_candidate_admission(scope, job)
        validate_runtime_build(plan)
        if DockerEngine.current(interactive=False) != review.engine:
            raise ValueError("Docker endpoint changed; review the candidate again")
        with approved_docker(review.engine, review.daemon) as docker:
            _verify_image(docker, job, review.image_id)
            return run_device_probe(
                docker,
                review.engine,
                review.daemon,
                scope.prefix,
                family=plan.family,
                image_id=review.image_id,
                groups=gpu_groups(),
                user=f"{os.getuid()}:{os.getgid()}",
            )

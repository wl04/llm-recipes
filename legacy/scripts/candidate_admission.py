"""Creation evidence and durable admission for a standalone build image."""

import hashlib
import json
import os
from dataclasses import dataclass

from candidate_creation import CREATION_RECEIPT, valid_daemon_identity
from docker_endpoint import DockerEngine
from pinned_docker import BoundDocker, approved_docker, docker_object, image_path
from private_records import read_bounded_record, read_private_record, replace_private_record
from runtime_build_jobs import BuildJob, BuildScope, validate_runtime_build_image

_DISPOSAL_INTENT = "candidate-disposal.json"


@dataclass(frozen=True)
class CandidateCreation:
    engine: DockerEngine
    daemon: str
    proof: str


def read_candidate_creation(scope: BuildScope, job: BuildJob) -> CandidateCreation:
    raw = read_bounded_record(job.attempt_directory(scope) / CREATION_RECEIPT)
    value = docker_object(raw.decode())
    daemon, endpoint = value.get("daemon"), value.get("endpoint")
    if (
        set(value) != {"schema", "job", "attempt", "plan", "image", "daemon", "endpoint"}
        or type(value["schema"]) is not int
        or value["schema"] != 1
        or value["job"] != job.identifier
        or value["attempt"] != job.attempt
        or value["plan"] != job.plan_sha256
        or value["image"] != job.image_id
        or not isinstance(daemon, str)
        or not valid_daemon_identity(daemon)
        or not isinstance(endpoint, str)
    ):
        raise ValueError("Candidate creation receipt disagrees with the successful build")
    engine = DockerEngine.from_endpoint(endpoint, interactive=False)
    if engine.endpoint != endpoint:
        raise ValueError("The receipted Docker socket is redirected")
    return CandidateCreation(engine, daemon, hashlib.sha256(raw).hexdigest())


def inspect_candidate_image(
    job: BuildJob, image: str, docker: BoundDocker
) -> dict[str, object] | None:
    status, body = docker.request_result("GET", f"{image_path(image)}/json")
    if status == 404 and docker_object(body).get("message") == f"No such image: {image}":
        return None
    if status != 200:
        raise ValueError(f"Cannot inspect the candidate image: Docker HTTP {status}")
    row = docker_object(body)
    validate_runtime_build_image(job, image, row)
    return row


def require_candidate_admission(scope: BuildScope, job: BuildJob) -> None:
    """Reject even an incomplete disposal intent under the prefix trial guard."""
    directory = job.attempt_directory(scope)
    if directory.resolve(strict=True) != directory:
        raise ValueError(f"Redirected candidate build attempt: {directory}")
    try:
        (directory / _DISPOSAL_INTENT).lstat()
    except FileNotFoundError:
        return
    raise ValueError("Cannot use the image after candidate image disposal has started")


def require_candidate_test_admission(scope: BuildScope, job: BuildJob) -> None:
    """Check image availability with the shared prefix trial guard held through approval."""
    if job.image_id is None:
        return
    require_candidate_admission(scope, job)
    try:
        creation = read_candidate_creation(scope, job)
    except FileNotFoundError:
        # Builds without a receipt cannot be disposed of by managed cleanup.
        return
    with approved_docker(creation.engine, creation.daemon) as docker:
        if inspect_candidate_image(job, job.image_id, docker) is None:
            raise ValueError("Cannot approve tests: the receipted candidate image is absent")


def record_candidate_disposal(scope: BuildScope, job: BuildJob, image: str, proof: str) -> None:
    """Retain exact deletion intent under the exclusive prefix trial guard before DELETE."""
    attempt = job.attempt_directory(scope)
    if attempt.resolve(strict=True) != attempt:
        raise ValueError(f"Redirected candidate build attempt: {attempt}")
    content = json.dumps({"schema": 1, "image": image, "proof": proof}).encode()
    directory = os.open(attempt, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        try:
            saved = read_private_record(directory, _DISPOSAL_INTENT, max_bytes=len(content))
        except FileNotFoundError:
            replace_private_record(directory, _DISPOSAL_INTENT, content)
        else:
            if saved != content:
                raise ValueError(
                    "Candidate image disposal intent disagrees with the approved image"
                )
            os.fsync(directory)
    finally:
        os.close(directory)

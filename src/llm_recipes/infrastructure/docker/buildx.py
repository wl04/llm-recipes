"""Isolate the Docker CLI plugin search path and writable Buildx state."""

import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.docker.policy import Route
from llm_recipes.infrastructure.processes import Result


class BuildFailed(Problem):
    """A Dockerfile command terminated without producing an operation image."""

    def __init__(self, detail: str) -> None:
        super().__init__(Reason.FAILED, detail)


# Project only completed server failures and the two ownership labels. Quote each
# value so unrelated builds cannot introduce delimiters or forge another label.
FAILURE_FORMAT = (
    '{{if and (eq .Status "failed") .CompletedAt .Error .Error.Code}}'
    'operation={{range .Labels}}{{if eq .Name "llm-recipes.operation"}}'
    '{{printf "%q" .Value}}{{end}}{{end}} '
    'bundle={{range .Labels}}{{if eq .Name "llm-recipes.bundle"}}'
    '{{printf "%q" .Value}}{{end}}{{end}} '
    "error={{.Error.Message}}{{end}}"
)
HISTORY_LIMIT = 8


def command_failure(message: str) -> str | None:
    """Recognize a terminal RUN exit, not an RPC, cancellation or export error."""
    match = re.fullmatch(
        r'(?:rpc error: code = Unknown desc = )?(?:failed to solve: )?process "(.+)" '
        r"did not complete successfully: exit code: ([1-9][0-9]{0,2})",
        message.strip(),
    )
    if not match or int(match[2]) > 255:
        return None
    command = match[1]
    if "cmake -S " in command and "--target strata-vision " in command:
        step = "Strata vision CMake step"
    elif "cmake -S " in command:
        step = "CMake step"
    else:
        step = "BuildKit command"
    return f"{step} failed (exit {match[2]})"


def rejected_command(result: Result) -> str | None:
    if result.code != 1 or result.out.strip():
        return None
    last = result.err.rstrip().rpartition("\n")[2].removeprefix("ERROR: ")
    last = last.removeprefix("failed to build: ")
    return command_failure(last) if last.startswith("failed to solve: ") else None


def _privileged_config() -> Path:
    # A user-owned --config could supply a CLI plugin to sudo. Only Docker creates this path.
    parent = Path("/run")
    info = parent.lstat()
    if not stat.S_ISDIR(info.st_mode) or info.st_uid != 0 or info.st_mode & 0o022:
        raise Problem(Reason.UNAVAILABLE, "Docker builds require a protected system /run directory")
    path = parent / f"llm-recipes-build-{uuid4().hex}"
    try:
        path.lstat()
    except FileNotFoundError:
        return path
    raise Problem(Reason.UNAVAILABLE, "Docker build configuration path already exists")


@contextmanager
def build_config(route: Route, context: Path) -> Iterator[str]:
    """Never reuse a configuration or run privileged cleanup commands."""
    if route == "cached":
        try:
            path = _privileged_config()
        except OSError as exc:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect build storage in /run") from exc
        if path.is_relative_to(context):
            raise Problem(Reason.INVALID, "Docker configuration overlaps the build context")
        yield str(path)
        return

    if context == Path("/tmp"):
        raise Problem(Reason.INVALID, "Docker configuration overlaps the build context")
    try:
        directory = TemporaryDirectory(dir="/tmp", prefix="llm-recipes-build-")
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot create private Docker build storage") from exc
    try:
        yield directory.name
    finally:
        try:
            directory.cleanup()
        except OSError as exc:
            raise Problem(Reason.UNCERTAIN, "Build cleanup failed. Reconcile in Jobs.") from exc


def build_error(result: Result) -> str:
    """Return only known categories and exit status, never arbitrary build output."""
    message = result.err.lower().strip()
    if "no space left on device" in message:
        cause = "No space left on device"
    elif "/buildx" in message and ("mkdir " in message or "open " in message):
        cause = "Buildx cannot write its state"
    elif "buildx component" in message and "missing or broken" in message:
        cause = "Buildx is unavailable"
    elif message.startswith("sudo:") or "permission denied while trying to connect" in message:
        cause = "Docker access denied"
    elif "failed to solve" in message:
        cause = "BuildKit could not complete the build"
    else:
        cause = "Docker build error"
    return f"{cause} (exit {result.code})"

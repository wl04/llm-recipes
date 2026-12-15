"""Start and stop the server of a launcher recipe for the duration of a baseline.

The runner never builds Docker commands itself: it reuses the launcher's validated start and stop
commands, under a dedicated instance name so an instance the user started is never touched.
"""

import os
import shlex
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import doctor
import launcher
from command_hints import command_hint
from docker_endpoint import DockerEngine
from launcher import LaunchOptions, Recipe
from serving_start import ServingContainer, create_serving_container

from baseline import host

INSTANCE = "baseline"
GPU_IN_USE_GIB = 2.0
RESOLVE_ATTEMPTS = 20
SLOW_COMMAND_TIMEOUT_S = 300.0
SUDO_TICKET_RENEW_INTERVAL_S = 30.0
SUDO_TICKET_RENEW_TIMEOUT_S = 5.0


class LifecycleError(Exception):
    """The server could not be started or stopped; the message says what to do."""


@dataclass(frozen=True)
class StartedServer:
    """A running server: where to measure it, and what to record about it."""

    cgroup: Path
    meta: dict[str, Any]


def _non_interactive(command: list[str]) -> list[str]:
    """Make a ``sudo`` command fail instead of prompting for a password mid-run."""
    return [command[0], "-n", *command[1:]] if command and command[0] == "sudo" else command


@contextmanager
def maintain_sudo_ticket(warn: Callable[[str], None]) -> Iterator[None]:
    """Renew the existing ticket noninteractively until the managed run leaves this scope."""
    stopped = threading.Event()

    def renew() -> None:
        while not stopped.wait(SUDO_TICKET_RENEW_INTERVAL_S):
            result = host.run_command(["sudo", "-n", "-v"], SUDO_TICKET_RENEW_TIMEOUT_S)
            if result.returncode:
                detail = result.stderr.strip() or "sudo validation failed"
                warn(f"Cannot renew sudo credentials ({detail}); cleanup may need manual help")
                return

    worker = threading.Thread(target=renew, name="baseline-sudo-renewal")
    worker.start()
    try:
        yield
    finally:
        stopped.set()
        worker.join()


class ContainerControl:
    """Lifecycle of one launcher container, with every outside dependency injectable."""

    def __init__(
        self,
        recipe: Recipe,
        options: LaunchOptions,
        *,
        run: host.Run = host.run_command,
        slow_run: host.Run = lambda command: host.run_command(command, SLOW_COMMAND_TIMEOUT_S),
        diagnose: Callable[[Recipe, Path], list[doctor.Finding]] = doctor.diagnose,
        gpu_vram_gib: Callable[[], float | None] = lambda: None,
        resolve: Callable[[str], host.ContainerInfo] | None = None,
        gpu_groups: Callable[[], list[int]] = launcher.gpu_groups,
        sleep: Callable[[float], None] = time.sleep,
        record_facts: Callable[[host.ContainerInfo, DockerEngine], dict[str, object]] = (
            lambda _info, _engine: {}
        ),
        repo_scripts: Path | None = None,
        docker_engine: Callable[[], DockerEngine] = lambda: DockerEngine.current(interactive=False),
    ) -> None:
        self._recipe = recipe
        self._options = options
        self._run = run
        self._slow_run = slow_run
        self._diagnose = diagnose
        self._gpu_vram_gib = gpu_vram_gib
        self._resolve = resolve
        self._gpu_groups = gpu_groups
        self._sleep = sleep
        self._record_facts = record_facts
        self._repo_scripts = repo_scripts
        self._docker_engine = docker_engine
        self._container: ServingContainer | None = None

    def preflight(self) -> None:
        """Refuse to start unless the recipe is prepared and the machine is free for it.

        Raises:
            LifecycleError: diagnostics failed, another launcher instance runs, or the GPU is
                already holding memory.
        """
        failed = [
            f"{item.name}: {item.detail}"
            for item in self._diagnose(self._recipe, self._options.models)
            if item.status == "FAIL"
        ]
        if failed:
            raise LifecycleError("The recipe is not ready:\n" + "\n\n".join(failed))
        listing = self._run(
            _non_interactive(
                [
                    "sudo", "docker", "ps",
                    "--filter", f"label={host.MANAGED_LABEL}=true",
                    "--format", f'{{{{.Label "{host.INSTANCE_LABEL}"}}}}',
                ]
            )
        )  # fmt: skip
        if listing.returncode:
            raise LifecycleError(
                f"Docker inspection failed: {listing.stderr.strip()}. "
                "Re-run to refresh sudo credentials."
            )
        names = listing.stdout.split()
        if names:
            stop = (
                ["llm-recipes", "stop"]
                if shutil.which("llm-recipes")
                else ["python3", str(Path(launcher.__file__).with_name("launch.py")), "stop"]
            )
            raise LifecycleError(
                f"Launcher instance(s) already running: {', '.join(names)}."
                + command_hint("Stop the running instances", *([*stop, name] for name in names))
            )
        used = self._gpu_vram_gib()
        if used is not None and used > GPU_IN_USE_GIB:
            raise LifecycleError(
                f"The GPU already holds {used:.1f} GiB. Close the application or server using it "
                "so the baseline starts from an idle GPU."
            )

    def start(self) -> StartedServer:
        """Start the container detached and resolve its cgroup.

        Raises:
            LifecycleError: the options are invalid, Docker refused, or the container is gone.
        """
        try:
            command = launcher.start_command(
                self._recipe,
                self._options,
                groups=self._gpu_groups(),
                uid=os.getuid(),
                gid=os.getgid(),
                repo_scripts=self._repo_scripts,
            )
            launcher.prepare_start(self._recipe, self._options)
            engine = self._docker_engine()
            container = create_serving_container(command, engine)
        except subprocess.CalledProcessError as error:
            detail = (error.stderr or "").strip() or "Docker did not create the container"
            raise LifecycleError(f"Docker could not create the server: {detail}") from error
        except (ValueError, OSError) as error:
            raise LifecycleError(f"Cannot start {self._recipe.name}: {error}") from error
        self._container = container
        argv = container.start_command(attached=False)
        result = self._slow_run(argv)
        if result.returncode:
            raise LifecycleError(f"Docker could not start the server: {result.stderr.strip()}")
        info = self._wait_for_container(container)
        try:
            facts = self._record_facts(info, container.engine)
        except (ValueError, OSError) as error:
            raise LifecycleError(f"Cannot record the start facts: {error}") from error
        return StartedServer(
            info.cgroup,
            {
                "instance": self._options.name,
                "container_id": info.container_id,
                "image": info.image,
                "image_id": info.image_id,
                "logs": str(self._options.logs),
                "launch_command": shlex.join(_non_interactive(command)),
                "launch_facts": facts or None,
            },
        )

    def _wait_for_container(self, container: ServingContainer) -> host.ContainerInfo:
        last = ""
        for _ in range(RESOLVE_ATTEMPTS):
            try:
                if self._resolve is None:
                    info = host.resolve_container(
                        self._options.name,
                        run=lambda command: self._run(container.engine.argv(*command[3:])),
                    )
                else:
                    info = self._resolve(self._options.name)
            except host.HostError as error:
                last = str(error)
                self._sleep(0.5)
            else:
                if not container.identity.startswith(info.container_id):
                    raise LifecycleError("The baseline instance belongs to a different container")
                return info
        raise LifecycleError(f"The container did not appear: {last}")

    def is_running(self) -> bool:
        """Whether the container is still running."""
        return self._listed()

    def _listed(self, *, include_stopped: bool = False) -> bool:
        container = self._container
        if container is None:
            return False
        identity = container.identity
        scope = ["--all"] if include_stopped else []
        result = self._run(
            container.engine.argv(
                "ps", *scope, "--no-trunc", "--filter", f"id={identity}", "--format", "{{.ID}}"
            )
        )
        if result.returncode:
            detail = result.stderr.strip() or "Docker inspection failed"
            raise LifecycleError(
                f"Cannot inspect baseline container {identity}: {detail}."
                + command_hint(
                    "After checking Docker and sudo access, stop the baseline container",
                    DockerEngine(container.engine.endpoint, interactive=True).argv(
                        "stop", identity
                    ),
                )
            )
        observed = result.stdout.split()
        if observed not in ([], [identity]):
            raise LifecycleError("Docker returned an unexpected container identity")
        return bool(observed)

    def stop(self) -> None:
        """Stop and retire the owned container, including one that did not start."""
        container = self._container
        if container is None:
            return
        self._require_owning_daemon(container)
        if self.is_running():
            self._retire(container, "stop")
        if self._listed(include_stopped=True):
            self._retire(container, "rm")
            if self._listed(include_stopped=True):
                raise LifecycleError(
                    f"Container {container.identity} remains on {container.engine.endpoint}"
                )
        self._require_owning_daemon(container)

    def _require_owning_daemon(self, container: ServingContainer) -> None:
        try:
            daemon = container.engine.identity()
        except (OSError, ValueError, subprocess.SubprocessError) as error:
            raise LifecycleError(
                "Cannot confirm the Docker daemon for isolate cleanup."
                + command_hint(
                    "After checking Docker and sudo access, stop the baseline container",
                    DockerEngine(container.engine.endpoint, interactive=True).argv(
                        "stop", container.identity
                    ),
                )
            ) from error
        if daemon != container.daemon:
            raise LifecycleError("Docker daemon changed since the isolate was created")

    def _retire(self, container: ServingContainer, action: str) -> None:
        identity = container.identity
        result = self._slow_run(container.engine.argv("container", action, identity))
        if result.returncode and self._listed(include_stopped=action == "rm"):
            engine = DockerEngine(container.engine.endpoint, interactive=True)
            raise LifecycleError(
                f"Docker could not {action} {identity} ({result.stderr.strip()})."
                + command_hint(
                    "Resolve the baseline container", engine.argv("container", action, identity)
                )
            )

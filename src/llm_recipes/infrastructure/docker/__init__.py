"""Local Docker CLI boundary. A reviewed engine never renegotiates access."""

import re
from collections import deque
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from llm_recipes.application.diagnostics import Check
from llm_recipes.application.runtimes.bundles import check_reference, check_sha256
from llm_recipes.application.runtimes.capacity import Capacity
from llm_recipes.application.runtimes.docker_build import build_flags
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.docker import capacity, usage
from llm_recipes.infrastructure.docker.buildx import (
    FAILURE_FORMAT,
    HISTORY_LIMIT,
    BuildFailed,
    build_config,
    build_error,
    command_failure,
    rejected_command,
)
from llm_recipes.infrastructure.docker.policy import LABEL, Launch, Mount, Route
from llm_recipes.infrastructure.docker.policy import Engine as Engine
from llm_recipes.infrastructure.docker.receipt import Container, Creation, parse
from llm_recipes.infrastructure.hardware import GPU
from llm_recipes.infrastructure.processes import Result, Runner

_SUDO = "/usr/bin/sudo"
_SOCKET = "unix:///var/run/docker.sock"


_SENSITIVE = re.compile(
    r"authorization|bearer(?:\s|$)|api[ _-]?key|passw(?:or)?d|secret|"
    r"(?:token|cookie|session)[\\\"']*\s*[:=]|(?:hf_|sk-|ghp_)[a-z0-9_-]{5,}|https?://[^\s]+[@?]",
    re.IGNORECASE,
)
# A Docker tail can begin inside a sensitive object or array, without its key.
# Treat possible structured values as private even when the record is incomplete.
_FRAGMENT = re.compile(
    r"[{}\]:'\",]|\\[\"']|\[\s*(?:$|[\[\]{}'\"\\])|"
    r"\[?\s*(?:true|false|null|-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)\s*(?:$|[,}\]])"
)


def _safe_logs(stream: str) -> Iterator[str]:
    pending_value = False
    if not stream:
        return
    # Docker delimits records with LF. Other Unicode line breaks may be inside a JSON string.
    for line in stream.removesuffix("\n").split("\n"):
        text = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", line)
        text = "".join(c for c in text.replace("\t", " ") if c.isprintable())
        value = text.strip()
        if not value:
            yield ""
            continue
        sensitive = _SENSITIVE.search(value) is not None
        hide = pending_value or sensitive or _FRAGMENT.match(value) is not None
        pending_value = sensitive and value.lower().endswith((":", "=", "bearer"))
        yield "[redacted]" if hide else text[:4096]


def _read(result: Result, resource: str = "docker") -> str:
    if result.code == 0:
        return result.out.strip()
    message = result.err.lower().strip()
    if message.startswith("sudo:") and re.search(
        r"password\s+is\s+required|^sudo: interactive authentication is required$", message
    ):
        raise Problem(
            Reason.INTERACTIVE,
            "Docker requires foreground access",
            resource,
            "Authenticate and inspect in the foreground",
        )
    if "permission denied" in message or message.startswith("sudo:"):
        raise Problem(Reason.DENIED, "Docker access denied", resource, "Check local permissions")
    if re.search(
        r"^(?:error(?: response from daemon)?: )?no such (?:container|image|object):", message
    ):
        raise Problem(Reason.MISSING, "Local Docker resource missing", resource)
    raise Problem(Reason.UNAVAILABLE, "Docker inspection unavailable", resource, "Retry inspection")


@dataclass(frozen=True, slots=True)
class Docker:
    run: Runner
    endpoint: str = _SOCKET
    context: str = "default"
    gpus: Callable[[], tuple[GPU, ...]] | None = None
    long_run: Runner | None = None

    def _sudo_prefix(self) -> tuple[str, ...]:
        # The system can select a different sudo implementation between commands.
        version = self.run((_SUDO, "-V"))
        # sudo-rs does not support -N and manages renewal of its own timestamp.
        if version.code == 0 and version.out.startswith("sudo-rs "):
            return (_SUDO, "-n", "--")
        return (_SUDO, "-n", "-N", "--")

    def _command(self, route: Route, *args: str, config: str = "/proc/self") -> Result:
        if self.context != "default" or self.endpoint not in (_SOCKET, "unix:///run/docker.sock"):
            raise Problem(Reason.UNSUPPORTED, "Only the local system Docker socket is supported")
        if route not in ("direct", "cached"):
            raise Problem(Reason.INVALID, "Unknown Docker access route")
        prefix = self._sudo_prefix() if route == "cached" else ()
        # Avoid reading the user's or root's config, credentials, proxies and contexts.
        long = args[:1] == ("build",) or args[:2] in (("image", "pull"), ("container", "wait"))
        run = self.long_run if long and self.long_run else self.run
        return run((*prefix, "/usr/bin/docker", "--config", config, "--host", self.endpoint, *args))

    def _probe(self, route: Route) -> Engine:
        info = _read(self._command(route, "info", "--format", "{{.ID}} {{.ServerVersion}}"))
        match = re.fullmatch(
            r"([a-zA-Z0-9][a-zA-Z0-9:-]{0,127}) ([0-9]{1,3}\.[0-9]+\.[0-9]+[a-zA-Z0-9.+~-]*)", info
        )
        if not match:
            raise Problem(Reason.FAILED, "Invalid Docker identity")
        return Engine(self.endpoint, match[1], route, match[2])

    def access(self) -> Engine:
        try:
            return self._probe("direct")
        except Problem as error:
            if error.reason != Reason.DENIED:
                raise
        try:
            return self._probe("cached")
        except Problem as blocked:
            if blocked.reason == Reason.MISSING:
                raise Problem(Reason.DENIED, "Access denied; sudo unavailable") from blocked
            raise

    def reconnect(self, original: Engine, launch: Launch) -> Engine:
        """Refresh access for an existing effect, not for dispatch of a new launch."""
        current = self.access()
        current.require_scope(original.endpoint, original.daemon)
        launch.step(current)
        return current

    def authenticate(self) -> Engine:
        """Explicit foreground operation. Repeat access inspection, never pending work."""
        try:
            return self.access()
        except Problem as error:
            if error.reason != Reason.INTERACTIVE:
                raise
        if self.run((_SUDO, "-v"), foreground=True).code:
            raise Problem(Reason.DENIED, "Foreground authentication failed")
        return self.access()

    def check(self) -> Check:
        def inspect() -> str:
            engine = self.access()
            return f"{engine.endpoint} {engine.daemon} {engine.version} {engine.route}"

        return Check("docker", inspect)

    def _require(self, engine: Engine) -> None:
        if engine.endpoint != self.endpoint or self._probe(engine.route) != engine:
            raise Problem(Reason.CHANGED, "Docker engine changed", "docker", "Review again")

    def _query(
        self, engine: Engine, *args: str, resource: str = "docker", config: str = "/proc/self"
    ) -> str:
        self._require(engine)
        result = self._command(engine.route, *args, config=config)
        self._require(engine)
        return _read(result, resource)

    def capacity(self, engine: Engine) -> Capacity:
        """Measure the reviewed engine's image stores without renegotiating access."""
        try:
            self._require(engine)
            info = _read(self._command(engine.route, "info", "--format", capacity.INFO))
            result = capacity.observe(engine, info)
            self._require(engine)
        except Problem, OSError, ValueError, RecursionError:
            return Capacity()
        return result

    def inventory(self, engine: Engine) -> tuple[str, ...]:
        rows = self._query(engine, "container", "ls", "--all", "--no-trunc", "--quiet").splitlines()
        if len(set(rows)) != len(rows) or any(
            not re.fullmatch("[0-9a-f]{64}", row) for row in rows
        ):
            raise Problem(Reason.FAILED, "Invalid Docker inventory")
        return tuple(rows)

    def require_unused(
        self,
        engine: Engine,
        *,
        path: Path | None = None,
        objects: frozenset[tuple[int, int]] = frozenset(),
        image: str = "",
    ) -> None:
        before = self.inventory(engine)
        for key in before:
            text = self._query(engine, "container", "inspect", "--format", usage.CONTAINER, key)
            usage.require_unused(text, key, image, path, objects)
        if set(before) != set(self.inventory(engine)):
            raise Problem(Reason.CHANGED, "Container inventory changed during inspection")
        if image:
            if not re.fullmatch("sha256:[a-f0-9]{64}", image):
                raise Problem(Reason.INVALID, "Expected an immutable image ID")
            text = self._query(engine, "image", "inspect", "--format", usage.IMAGE, image)
            usage.require_untagged(text, image)

    def confirm_absent(self, engine: Engine, image: str) -> None:
        try:
            self.image(engine, image)
        except Problem as exc:
            if exc.reason != Reason.MISSING:
                raise
        else:
            raise Problem(Reason.UNCERTAIN, "Image still present; do not repeat removal", image)
        ids = self._query(engine, "image", "ls", "--all", "--no-trunc", "--quiet").splitlines()
        if image in ids or any(not re.fullmatch("sha256:[a-f0-9]{64}", key) for key in ids):
            raise Problem(Reason.UNCERTAIN, "Image inventory is inconclusive", image)

    def remove_image(self, engine: Engine, image: str, guard: Callable[[], None]) -> None:
        def check_scope() -> None:
            try:
                self.require_unused(engine, image=image)
                self._require(engine)
            except Problem as exc:
                raise Problem(Reason.FAILED, "Image removal not dispatched", image) from exc

        check_scope()
        guard()
        # The journal transaction can outlive the daemon or its ownership evidence.
        check_scope()
        try:
            result = self._command(engine.route, "image", "rm", "--no-prune", image)
            self._require(engine)
            _read(result, image)
            self.confirm_absent(engine, image)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Confirm removal of the exact image", image) from exc

    def image(self, engine: Engine, reference: str) -> str:
        if not re.fullmatch(
            r"[a-zA-Z0-9][a-zA-Z0-9./_:-]{0,511}(?:@sha256:[0-9a-f]{64})?", reference
        ):
            raise Problem(Reason.INVALID, "Invalid local image reference")
        identity = self._query(
            engine, "image", "inspect", "--format", "{{.Id}}", reference, resource=reference
        )
        if not re.fullmatch("sha256:[0-9a-f]{64}", identity):
            raise Problem(Reason.FAILED, "Invalid Docker image identity")
        if reference.startswith("sha256:") and reference != identity:
            raise Problem(Reason.CHANGED, "Docker image changed", reference)
        return identity

    def base(self, engine: Engine, reference: str) -> str:
        check_reference(reference)
        line = self._query(
            engine,
            "image",
            "inspect",
            "--format",
            "{{.Id}} {{.Os}}/{{.Architecture}}",
            reference,
            resource=reference,
        )
        if not re.fullmatch("sha256:[a-f0-9]{64} linux/amd64", line):
            raise Problem(Reason.CHANGED, "Base identity or platform mismatch")
        return line.split()[0]

    def pull_base(self, engine: Engine, reference: str) -> str:
        check_reference(reference)
        self._require(engine)
        try:
            self._query(engine, "image", "pull", "--quiet", "--platform=linux/amd64", reference)
            result = self.base(engine, reference)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Inspect pinned base before continuing") from exc
        return result

    def _build_images(self, engine: Engine, operation: str) -> str:
        return self._query(
            engine,
            "image",
            "ls",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label={LABEL}={operation}",
        )

    def _failed_build(self, engine: Engine, root: Path, bundle: str, operation: str) -> str | None:
        def history(*args: str) -> str:
            with build_config(engine.route, root) as config:
                return self._query(
                    engine, "buildx", "--builder", "default", "history", *args, config=config
                )

        records = history("ls", "--filter", "status=error", "--format", "{{.Ref}}")
        prefix = f'operation="{operation}" bundle="{bundle}" error='
        for ref in records.splitlines()[:HISTORY_LIMIT]:
            if not re.fullmatch("[a-z0-9]{1,64}", ref):
                continue
            evidence = history("inspect", "--format", FAILURE_FORMAT, ref)
            if evidence.startswith(prefix):
                return command_failure(evidence.removeprefix(prefix))
        return None

    def built(
        self, engine: Engine, bundle: str, operation: str, *, reconcile: Path | None = None
    ) -> str:
        check_sha256(bundle)
        if not re.fullmatch("[a-f0-9]{32}", operation):
            raise Problem(Reason.INVALID, "Invalid build intent")
        identity = self._build_images(engine, operation)
        if not identity and reconcile is not None:
            failure = self._failed_build(engine, reconcile, bundle, operation)
            if failure and not self._build_images(engine, operation):
                raise BuildFailed(failure)
        if not identity:
            raise Problem(Reason.UNCERTAIN, "No matching image on the original Docker daemon")
        if "\n" in identity:
            raise Problem(Reason.UNCERTAIN, "Multiple image results for this build")
        if not re.fullmatch("sha256:[a-f0-9]{64}", identity):
            raise Problem(Reason.UNCERTAIN, "Docker returned an invalid image ID")
        template = (
            '{{.Id}} {{.Os}}/{{.Architecture}} {{index .Config.Labels "llm-recipes.bundle"}} '
            '{{index .Config.Labels "llm-recipes.operation"}}'
        )
        evidence = self._query(engine, "image", "inspect", "--format", template, identity)
        if evidence != f"{identity} linux/amd64 {bundle} {operation}":
            raise Problem(Reason.CHANGED, "Runtime build identity changed")
        return identity

    def build(
        self, engine: Engine, root: Path, bundle: str, operation: str, *, network: bool
    ) -> str:
        check_sha256(bundle)
        if (
            not re.fullmatch("[a-f0-9]{32}", operation)
            or type(network) is not bool
            or root == Path("/")
            or root.resolve() != root
        ):
            raise Problem(Reason.INVALID, "Invalid build scope")
        with build_config(engine.route, root) as config:
            self._require(engine)
            failure = ""
            try:
                result = self._command(
                    engine.route,
                    "build",
                    *build_flags(network=network),
                    "--label",
                    f"{LABEL}={operation}",
                    "--label",
                    f"llm-recipes.bundle={bundle}",
                    str(root),
                    config=config,
                )
                if result.code:
                    failure = build_error(result)
                self._require(engine)
                if not failure:
                    image = result.out.strip()
                    if self.built(engine, bundle, operation) != image:
                        raise Problem(Reason.CHANGED, "Build result changed")
                    return image
                rejected = rejected_command(result)
                if rejected and not self._build_images(engine, operation):
                    raise BuildFailed(rejected)
            except BuildFailed:
                raise
            except Problem as exc:
                detail = f"{failure}. {exc.detail}" if failure else exc.detail
                raise Problem(Reason.UNCERTAIN, f"{detail}. Reconcile in Jobs.") from exc
            raise Problem(Reason.UNCERTAIN, f"{failure}. Reconcile in Jobs.")

    def inspect(self, engine: Engine, identity: str, launch: Launch | None = None) -> Container:
        if not re.fullmatch("[0-9a-f]{64}", identity):
            raise Problem(Reason.INVALID, "Full container ID required")
        output = self._query(engine, "container", "inspect", identity, resource=identity)
        return parse(engine, identity, output, launch)

    def _require_inputs(self, launch: Launch) -> None:
        for mount in launch.mounts:
            if Mount.capture(Path(mount.source), mount.target) != mount:
                raise Problem(Reason.CHANGED, "Bind source changed", mount.target)
        if launch.gpu:
            if self.gpus is None:
                raise Problem(Reason.UNAVAILABLE, "No device probe configured")
            if launch.gpu not in self.gpus():
                raise Problem(Reason.CHANGED, "GPU selection changed", launch.gpu.claim)

    def create(self, engine: Engine, launch: Launch) -> Creation:
        """Call only after recording durable intent for this unique operation label."""
        launch.step(engine)
        self.image(engine, launch.image)
        self._require_inputs(launch)
        argv = launch.argv()
        self._require(engine)
        try:
            identity = _read(self._command(engine.route, *argv))
            created = self.inspect(engine, identity, launch)
            self._require_inputs(launch)
            if created.status != "created" or created.running:
                raise Problem(Reason.CHANGED, "Unexpected container state")
        except Problem as error:
            raise Problem(
                Reason.UNCERTAIN,
                "Cannot confirm creation",
                launch.operation,
                "Reconcile the operation label before continuing",
            ) from error
        return Creation(engine, launch, identity)

    def recover(self, engine: Engine, launch: Launch) -> Creation:
        launch.step(engine)
        matches = self._query(
            engine,
            "container",
            "ls",
            "--all",
            "--quiet",
            "--no-trunc",
            "--filter",
            f"label={LABEL}={launch.operation}",
        ).splitlines()
        if len(matches) != 1:
            raise Problem(Reason.UNCERTAIN, "No unique container for this operation")
        self.inspect(engine, matches[0], launch)
        return Creation(engine, launch, matches[0])

    def logs(self, creation: Creation, limit: int) -> tuple[str, ...]:
        if type(limit) is not int or not 1 <= limit <= 2000:
            raise Problem(Reason.INVALID, "Expected 1 to 2000 log lines")
        engine, container = creation.engine, creation.container
        self.inspect(engine, container, creation.launch)
        self._require(engine)
        result = self._command(engine.route, "container", "logs", "--tail", str(limit), container)
        _read(result, container)
        self.inspect(engine, container, creation.launch)
        lines = deque(_safe_logs(result.out), maxlen=limit)
        lines.extend(_safe_logs(result.err))
        return tuple(lines)

    def convert(self, creation: Creation, *, recover: bool = False) -> None:
        engine, key, launch = creation.engine, creation.container, creation.launch
        if launch.kind != "convert":
            raise Problem(Reason.INVALID, "Expected a conversion container")
        waited = ""
        try:
            if not recover:
                current = self.inspect(engine, key, launch)
                if current.status != "created" or current.running:
                    raise Problem(Reason.CHANGED, "Unexpected converter state")
                self._require_inputs(launch)
                if self._query(engine, "container", "start", key) != key:
                    raise Problem(Reason.CHANGED, "Unexpected converter receipt")
                waited = self._query(engine, "container", "wait", key)
            observed = self.inspect(engine, key, launch)
            if (
                observed.status != "exited"
                or observed.running
                or observed.exit_code is None
                or (not recover and str(observed.exit_code) != waited)
            ):
                raise Problem(Reason.CHANGED, "Unconfirmed converter exit")
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Inspect converter before continuing", key) from exc
        if observed.exit_code != 0:
            raise Problem(Reason.FAILED, "Conversion exited unsuccessfully", key)

    def start(self, creation: Creation) -> None:
        self._transition(creation, "start")

    def stop(self, creation: Creation) -> None:
        self._transition(creation, "stop")

    def _transition(self, creation: Creation, action: Literal["start", "stop"]) -> None:
        engine, identity, launch = creation.engine, creation.container, creation.launch
        launch.step(engine)
        current = self.inspect(engine, identity, launch)
        start = action == "start"
        if current.running == start or current.status != ("created" if start else "running"):
            raise Problem(Reason.CHANGED, "Unexpected container state", identity)
        if start:
            self._require_inputs(launch)
        self._require(engine)
        try:
            receipt = _read(self._command(engine.route, "container", action, identity))
            if receipt != identity:
                raise Problem(Reason.CHANGED, "Container receipt mismatch")
            observed = self.inspect(engine, identity, launch)
            if start:
                self._require_inputs(launch)
            if observed.running != start or observed.status != ("running" if start else "exited"):
                raise Problem(Reason.CHANGED, "Container state not confirmed")
        except Problem as error:
            raise Problem(
                Reason.UNCERTAIN,
                f"Cannot confirm container {action}",
                identity,
                "Reconcile the exact container",
            ) from error

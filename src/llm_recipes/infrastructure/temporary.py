"""Verify an approved profile under the preparation job's exclusive GPU and port claims."""

from dataclasses import dataclass, replace
from time import monotonic, sleep
from typing import TYPE_CHECKING
from uuid import UUID

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical, digest
from llm_recipes.domain.json_input import document
from llm_recipes.domain.preparation import Output, State, Work, ordered
from llm_recipes.infrastructure.database.endpoints import Endpoints
from llm_recipes.infrastructure.docker import Docker
from llm_recipes.infrastructure.docker.policy import Engine, Launch
from llm_recipes.infrastructure.docker.receipt import Creation, restore_launch

if TYPE_CHECKING:
    from llm_recipes.infrastructure.preparation import Preparation, Selected

_READY_SECONDS = 600
_PASSED: Options = (("model", "passed"), ("inference", "passed"))


def stop_temporary(docker: Docker, creation: Creation) -> None:
    try:
        state = docker.inspect(creation.engine, creation.container, creation.launch)
        if state.running and state.status == "running":
            docker.stop(creation)
            state = docker.inspect(creation.engine, creation.container, creation.launch)
        if state.running or state.status != "exited":
            raise Problem(Reason.UNCERTAIN, "Temporary exit not confirmed")
    except Problem as exc:
        raise Problem(Reason.UNCERTAIN, "Reconcile temporary instance", creation.container) from exc


def verification_step(selected: Selected) -> Step:
    profile = selected.profile
    needs = ordered(selected.target.needs)
    return Step(
        "verify",
        "verify:" + profile.id,
        (
            *selected.target.identity,
            ("profile", profile.id),
            ("lifecycle", "temporary"),
            ("runtime", selected.installation),
            ("port", profile.draft.port),
            ("settings", canonical(dict(profile.effective))),
            ("command", canonical(selected.plan.argv)),
            ("container_port", selected.plan.port),
        ),
        tuple(item.key for item in needs if item.state != State.DISABLED),
        size=0,
        access=("docker", "gpu", selected.engine.route, "loopback-publish", "egress-unrestricted"),
    )


@dataclass(frozen=True, slots=True)
class Temporary:
    preparation: Preparation
    work: Work

    @property
    def profile(self) -> str:
        return str(dict(self.work.step.inputs)["profile"])

    @property
    def installation(self) -> str:
        return str(dict(self.work.step.inputs)["runtime"])

    def _launch(self, intent: str) -> tuple[Engine, Launch]:
        from llm_recipes.infrastructure.serving import Serving

        serving = Serving(self.preparation, Endpoints(self.preparation.native.jobs.store))
        step = serving.resolve(self.profile)
        fields = dict(step.inputs)
        engine, launch = restore_launch(
            str(fields["engine"]), str(fields["launch"]), UUID(intent).hex
        )
        selected = self.preparation.select(self.profile)
        observed = serving.inputs(selected)
        if (
            verification_step(selected) != self.work.step
            or tuple(observed.values()) != self.work.inputs
            or engine != selected.engine
            or launch.kind != "serve"
            or launch.command != selected.plan.argv
            or launch.gpu != selected.profile.hardware
            or launch.host_port != selected.profile.draft.port
            or launch.container_port != selected.plan.port
            or launch.image != "sha256:" + observed[selected.installation].proof
            or fields["profile_revision"] != selected.profile.revision
            or fields["settings"] != canonical(dict(selected.profile.effective))
        ):
            raise Problem(Reason.CHANGED, "Temporary launch no longer matches review")
        return engine, launch

    def _creation(self, intent: str, creation: Creation) -> Resource:
        return Resource(
            digest(("temporary", intent)),
            Kind.VERIFICATION,
            "Temporary creation",
            canonical(
                {
                    "work": self.work.identity,
                    "intent": intent,
                    "container": creation.container,
                    **dict(creation.launch.step(creation.engine).inputs),
                }
            ),
            (("installation", self.installation),),
        )

    def _result(self, intent: str, container: str, checks: Options) -> Resource:
        return Resource(
            digest(("checks", intent)),
            Kind.VERIFICATION,
            "Temporary verification",
            canonical(
                {
                    "work": self.work.identity,
                    "intent": intent,
                    "container": container,
                    "profile": self.profile,
                    "checks": dict(checks),
                }
            ),
            (("creation", digest(("temporary", intent))), ("installation", self.installation)),
        )

    def _output(self) -> Output:
        identity = self.work.identity
        return Output(self.work.step.target, digest((identity, _PASSED)), identity)

    def inspect(self) -> Output | None:
        # The planner inspects a completed producer without its attempt token. Execution
        # and recovery separately require the exact attempt's receipt and confirmed exit.
        for record in self.preparation.profiles.catalog.consumers(self.installation):
            if record.kind != Kind.VERIFICATION:
                continue
            fields = document(record.payload.encode())
            if fields.get("work") != self.work.identity or "checks" not in fields:
                continue
            intent, container = fields.get("intent"), fields.get("container")
            if not isinstance(intent, str) or not isinstance(container, str):
                raise Problem(Reason.CHANGED, "Invalid temporary verification evidence")
            if record == self._result(intent, container, _PASSED):
                return self._output()
        return None

    def _checks(self, creation: Creation, intent: str) -> Options:
        from llm_recipes.infrastructure.serving import connection

        docker = self.preparation.native.images.docker
        verifier = self.preparation.verifier
        port = creation.launch.host_port
        if port is None:
            raise Problem(Reason.CHANGED, "Missing temporary endpoint")
        service = connection(creation.instance, port, creation.launch)

        def require_running() -> None:
            state = docker.inspect(creation.engine, creation.container, creation.launch)
            if state.status != "running" or not state.running:
                raise Problem(Reason.CHANGED, "Temporary instance no longer running")
            self.preparation.native.jobs.require_verification(intent, self.work.step)

        deadline = monotonic() + _READY_SECONDS
        while True:
            require_running()
            try:
                verifier.ready(service)
            except Problem as exc:
                if exc.reason not in (Reason.UNAVAILABLE, Reason.FAILED):
                    return (("model", "failed"),)
                remaining = deadline - monotonic()
                if remaining <= 0:
                    return (("model", "timeout"),)
                sleep(min(1, remaining))
            else:
                break
        try:
            return verifier.verify(service, (), require_running)
        except Problem as exc:
            if exc.reason != Reason.UNAVAILABLE:
                raise
            require_running()
            return (("model", "passed"), ("inference", "unconfirmed"))

    def _stop(self, creation: Creation) -> None:
        stop_temporary(self.preparation.native.images.docker, creation)

    def _confirmed(self, intent: str, creation: Creation) -> Output:
        expected = self._result(intent, creation.container, _PASSED)
        try:
            record = self.preparation.profiles.catalog.get(expected.id)
        except Problem as exc:
            if exc.reason == Reason.MISSING:
                raise Problem(Reason.FAILED, "Verification interrupted; no result") from exc
            raise
        if record != expected:
            raise Problem(Reason.FAILED, "Temporary verification failed", record.id)
        return self._output()

    def execute(self, intent: str) -> Output:
        native = self.preparation.native
        docker = native.images.docker
        catalog = self.preparation.profiles.catalog
        try:
            engine, launch = self._launch(intent)
            journal = launch.step(engine).inputs
            native.jobs.record_launch(intent, self.work.step, journal)
        except Problem as exc:
            raise Problem(Reason.FAILED, "Temporary launch precondition failed") from exc
        try:
            creation = docker.create(engine, launch)
        except Problem as exc:
            if exc.reason == Reason.UNCERTAIN:
                raise
            raise Problem(Reason.FAILED, "Temporary creation precondition failed") from exc
        try:
            native.jobs.record_creation(intent, self.work.step, journal, creation.container)
            catalog.publish((self._creation(intent, creation),))
            native.jobs.authorize_temporary_start(
                intent, self.work.step, journal, creation.container
            )
            docker.start(creation)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Inspect temporary creation") from exc
        try:
            checks = self._checks(creation, intent)
            catalog.publish((self._result(intent, creation.container, checks),))
        finally:
            self._stop(creation)
        return self._confirmed(intent, creation)

    def _unpublished_creation(self, intent: str, journal: Options) -> Creation:
        """Prove the exact container recorded before the catalog write and Start authorization."""
        fields = dict(journal)
        approved = dict(self.work.step.inputs)
        creation = Creation.restore(
            str(approved.get("engine")),
            str(fields.get("launch")),
            UUID(intent).hex,
            str(fields.get("created")),
        )
        launch = creation.launch
        images = [item.proof for item in self.work.inputs if item.key == self.installation]
        if (
            launch.kind != "serve"
            or launch.host_port != approved.get("port")
            or launch.container_port != approved.get("container_port")
            or launch.gpu is None
            or launch.gpu.claim != approved.get("device")
            or canonical(launch.command) != approved.get("command")
            or images != [launch.image.removeprefix("sha256:")]
        ):
            raise Problem(Reason.CHANGED, "Unpublished creation differs from verification")
        return creation

    def _restore(self, intent: str, journal: Options) -> Creation:
        try:
            receipt = self.preparation.profiles.catalog.get(digest(("temporary", intent)))
        except Problem as exc:
            if exc.reason != Reason.MISSING or dict(journal).get("start_authorized") is not False:
                raise
            return self._unpublished_creation(intent, journal)
        fields = document(receipt.payload.encode())
        creation = Creation.restore(
            str(fields.get("engine")),
            str(fields.get("launch")),
            UUID(intent).hex,
            str(fields.get("container")),
        )
        if receipt != self._creation(intent, creation):
            raise Problem(Reason.CHANGED, "Temporary creation receipt changed")
        return creation

    def recover(self, intent: str) -> Output:
        try:
            journal = self.preparation.native.jobs.launch(intent)
            if not journal:
                raise Problem(Reason.MISSING, "No launch journal")
            creation = self._restore(intent, journal)
            launch = creation.launch.step(creation.engine).inputs
            created = (*launch, ("created", creation.container))
            authorized = dict(journal).get("start_authorized")
            if type(authorized) is bool:
                matches = journal == (*created, ("start_authorized", authorized))
            else:
                # Older launch journals and a final receipt cannot prove Start was withheld.
                matches = journal in (launch, self._output().receipt())
            if not matches:
                raise Problem(Reason.CHANGED, "Temporary launch journal changed")
            docker = self.preparation.native.images.docker
            creation = replace(creation, engine=docker.reconnect(creation.engine, creation.launch))
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Cannot prove temporary creation") from exc
        if authorized is False:
            state = docker.inspect(creation.engine, creation.container, creation.launch)
            if state.running or state.status != "created":
                raise Problem(Reason.UNCERTAIN, "Unexpected state before verification start")
            raise Problem(Reason.FAILED, "Verification did not start")
        self._stop(creation)
        return self._confirmed(intent, creation)

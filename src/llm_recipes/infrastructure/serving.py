"""Connect immutable launch receipts to the local Docker and endpoint authorities."""

import os
import time
from dataclasses import dataclass, replace
from pathlib import Path
from uuid import UUID

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import Connection, InstanceKey
from llm_recipes.application.instances import Active
from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical, digest
from llm_recipes.domain.json_input import document
from llm_recipes.domain.preparation import Output, State, Work, ordered
from llm_recipes.infrastructure.database.endpoints import Endpoint, Endpoints
from llm_recipes.infrastructure.docker.policy import Launch, Mount
from llm_recipes.infrastructure.docker.receipt import Creation, restore_launch
from llm_recipes.infrastructure.preparation import Preparation, Selected


def connection(instance: InstanceKey, port: int, command: Launch) -> Connection:
    return Connection(
        instance,
        f"http://127.0.0.1:{port}/v1",
        command.command[-1],
        int(command.command[3] if command.command[3].isdecimal() else command.command[4]),
        None,
        (
            ("streaming", "configured"),
            ("images", "configured" if command.command[4] == "vision" else "disabled"),
            ("tools", "unknown"),
            ("reasoning", "unknown"),
        ),
    )


@dataclass(frozen=True)
class Serving:
    preparation: Preparation
    endpoints: Endpoints

    def inventory(self) -> tuple[str, ...]:
        self.preparation.native.images.docker.access()
        return tuple(e.instance for e in self.endpoints.list() if e.instance)

    def _creation(self, key: str) -> tuple[Creation, Endpoint, str, int, str, float]:
        endpoint = next((e for e in self.endpoints.list() if e.instance == key), None)
        if endpoint is None or not endpoint.identity:
            raise Problem(Reason.MISSING, "Instance no longer active", key)
        saved = self.preparation.profiles.catalog.get(key)
        data = document(saved.payload.encode())
        launch, receipt, profile = data.get("launch"), data.get("receipt"), data.get("profile")
        if (
            saved.kind != Kind.INSTANCE
            or not isinstance(launch, dict)
            or not isinstance(receipt, dict)
            or not isinstance(profile, str)
            or launch.get("service") != endpoint.service
            or launch.get("port") != endpoint.port
        ):
            raise Problem(Reason.CHANGED, "Serving snapshot changed")
        try:
            creation = Creation.restore(
                launch["engine"],
                launch["launch"],
                UUID(receipt["intent"]).hex,
                receipt["container"],
            )
            revision = int(launch["profile_revision"])
            started = float(receipt["started_at"])
        except (KeyError, AttributeError, TypeError, ValueError) as exc:
            raise Problem(Reason.CHANGED, "Incomplete serving snapshot") from exc
        if creation.instance != endpoint.identity or creation.launch.host_port != endpoint.port:
            raise Problem(Reason.CHANGED, "Serving identity changed")
        docker = self.preparation.native.images.docker
        engine = docker.reconnect(creation.engine, creation.launch)
        return replace(creation, engine=engine), endpoint, profile, revision, saved.label, started

    def creation(self, key: str) -> Creation:
        return self._creation(key)[0]

    def active(self, key: str) -> Active:
        creation, endpoint, profile, revision, name, started = self._creation(key)
        docker = self.preparation.native.images.docker
        state = docker.inspect(creation.engine, creation.container, creation.launch)
        if (state.status == "running") != state.running:
            raise Problem(Reason.CHANGED, "Inconsistent instance state")
        service = connection(creation.instance, endpoint.port, creation.launch)
        return Active(
            service,
            profile,
            name,
            revision,
            state.image,
            started,
            endpoint.port,
            endpoint.service,
            str(endpoint.revision),
            state.status,
            bool(endpoint.intent or endpoint.leases),
            creation.engine.route,
            creation.engine.version,
            bool(endpoint.clients),
        )

    def logs(self, instance: InstanceKey, limit: int) -> tuple[str, ...]:
        creation = self._creation(instance.key)[0]
        if creation.instance != instance:
            raise Problem(Reason.CHANGED, "Different instance")
        return self.preparation.native.images.docker.logs(creation, limit)

    def borrow(self, active: Active, intent: str) -> None:
        self.endpoints.borrow(active.port, active.connection.instance, "verify", intent=intent)

    def finish(self, key: str, intent: str) -> None:
        for endpoint in self.endpoints.list():
            if intent in endpoint.leases:
                if not endpoint.identity or endpoint.identity.key != key:
                    raise Problem(Reason.UNCERTAIN, "Consumer lease ownership changed")
                self.endpoints.finish(intent, endpoint.identity)
                return

    def inputs(self, selected: Selected) -> dict[str, Output]:
        target = selected.target
        if target.blockers or not target.estimate or target.estimate.fit not in ("fits", "warning"):
            raise Problem(
                Reason.BLOCKED, "Resolve profile compatibility and capacity before launch"
            )
        observed: dict[str, Output] = {}
        for item in ordered(target.needs):
            if item.state == State.DISABLED:
                continue
            if item.state == State.VERIFIED:
                observed[item.key] = Output(item.key, item.proof)
                continue
            step = item.producer
            if not step:
                raise Problem(Reason.BLOCKED, "Missing preparation input", item.key)
            work = Work(step, tuple(observed[key] for key in step.requires))
            found = self.preparation.inspect(work)
            if not found:
                raise Problem(Reason.BLOCKED, "Prepare the profile first", item.key)
            work.require(found)
            observed[item.key] = found
        return observed

    def resolve(self, profile: str) -> Step:
        selected = self.preparation.select(profile)
        inputs = self.inputs(selected)
        draft = selected.profile.draft
        self.preparation.host.check_port(draft.port)
        image = "sha256:" + inputs[selected.installation].proof
        mounts = [
            Mount.capture(Path(f.path), "/model/" + Path(f.name).name)
            for f in selected.inputs.variant.files
        ]
        refs = dict(draft.references)
        refs["installation"] = selected.installation
        for role, key in selected.conversions:
            record, root = self.preparation.native.verify(key)
            if record.fingerprint != inputs[key].proof:
                raise Problem(Reason.CHANGED, "Conversion changed before launch")
            name = "projector.gguf" if role == "projector" else role
            target = "/draft" if role == "draft" else "/model/" + name
            mounts.append(Mount.capture(root / name, target))
            refs["conversion:" + role] = key
        if selected.draft and "draft" not in dict(selected.conversions):
            mounts.extend(
                Mount.capture(Path(f.path), "/draft/" + f.name) for f in selected.draft.files
            )
        mounts.append(Mount.capture(selected.inputs.bundle.source, "/runtime"))
        launch = Launch(
            "serve",
            "0" * 32,
            image,
            os.getuid(),
            os.getgid(),
            selected.plan.argv,
            tuple(mounts),
            selected.profile.hardware,
            draft.port,
            selected.plan.port,
        )
        specification = launch.step(selected.engine)
        service = digest(
            (
                draft.served_id,
                image,
                selected.profile.effective,
                refs,
                [(key, inputs[key].proof) for _, key in selected.conversions],
            )
        )
        return Step(
            "start",
            profile,
            (
                *specification.inputs,
                ("argv", canonical(launch.argv())),
                ("endpoint", selected.engine.endpoint),
                ("daemon", selected.engine.daemon),
                ("profile_revision", selected.profile.revision),
                ("profile_name", draft.name),
                ("device", draft.device),
                ("port", draft.port),
                ("served_id", draft.served_id),
                ("image", image),
                ("service", service),
                ("references", canonical(refs)),
                ("settings", canonical(dict(selected.profile.effective))),
            ),
            access=("docker", "gpu", *specification.access),
        )

    def _stop(self, step: Step, intent: str, *, recover: bool) -> Options:
        docker = self.preparation.native.images.docker
        fields = dict(step.inputs)
        try:
            creation, endpoint, *_ = self._creation(step.target)
            if endpoint.intent != "stop:" + intent or endpoint.service != fields["service"]:
                raise Problem(Reason.UNCERTAIN, "Stop reservation changed")
            engine = creation.engine
            if not recover and (
                engine.route != fields.get("route")
                or engine.version != fields.get("engine_version")
            ):
                raise Problem(Reason.CHANGED, "Stop access changed")
            state = docker.inspect(engine, creation.container, creation.launch)
            if state.status == "running" and state.running and not recover:
                # Docker reports uncertainty for every failure after possible dispatch.
                docker.stop(creation)
            elif state.status != "exited" or state.running:
                raise Problem(Reason.CHANGED, "Exact stop not confirmed")
        except Problem as exc:
            if recover or exc.reason == Reason.UNCERTAIN:
                raise Problem(Reason.UNCERTAIN, "Cannot confirm the original stop") from exc
            raise Problem(Reason.FAILED, "Stop refused before dispatch") from exc
        return (("intent", intent), ("stopped", step.target))

    def transition(self, step: Step, intent: str, *, recover: bool) -> Options:
        if step.kind == "stop":
            return self._stop(step, intent, recover=recover)
        evidence: dict[str, object] = {}
        docker = self.preparation.native.images.docker
        fields = dict(step.inputs)
        if step.kind != "start":
            raise Problem(Reason.INVALID, "Expected start or stop")
        engine, launch = restore_launch(
            str(fields["engine"]), str(fields["launch"]), UUID(intent).hex
        )
        if recover:
            try:
                engine = docker.reconnect(engine, launch)
                creation = docker.recover(engine, launch)
            except Problem as exc:
                raise Problem(Reason.UNCERTAIN, "Cannot confirm the original creation") from exc
            evidence = dict(self.preparation.native.jobs.launch(intent))
            if evidence and evidence.get("created") != creation.container:
                raise Problem(Reason.UNCERTAIN, "Different container after creation")
        else:
            try:
                if self.resolve(step.target) != step:
                    raise Problem(Reason.CHANGED, "Launch changed before creation")
                creation = docker.create(engine, launch)
            except Problem as exc:
                if exc.reason == Reason.UNCERTAIN:
                    raise
                raise Problem(Reason.FAILED, "Launch precondition failed") from exc
            try:
                self.preparation.native.jobs.record_launch(
                    intent, step, (("created", creation.container),)
                )
                docker.start(creation)
            except Problem as exc:
                raise Problem(Reason.UNCERTAIN, "Inspect created instance") from exc
        try:
            observed = docker.inspect(engine, creation.container, launch)
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Cannot confirm the service state") from exc
        if recover and observed.running and not evidence:
            raise Problem(Reason.UNCERTAIN, "No receipt for this running container")
        if observed.status == "created" and (not recover or evidence):
            raise Problem(Reason.UNCERTAIN, "Start might still be pending")
        if observed.status in ("created", "exited") and not observed.running:
            raise Problem(Reason.FAILED, "Launch did not reach running", creation.container)
        if not observed.running or observed.status != "running":
            raise Problem(Reason.UNCERTAIN, "Check launch state")
        return (
            ("intent", intent),
            ("endpoint", engine.endpoint),
            ("daemon", engine.daemon),
            ("container", creation.container),
            ("started_at", time.time()),
        )

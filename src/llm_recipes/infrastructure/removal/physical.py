"""Join ownership evidence, container references and the durable removal journal."""

from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import InstanceKey
from llm_recipes.application.models.local import local_file
from llm_recipes.application.removal import CLEANUP
from llm_recipes.domain.contracts import Options, Problem, Reason, Step, canonical
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.docker import Engine
from llm_recipes.infrastructure.reports import Reports
from llm_recipes.infrastructure.storage.blobs import Blobs
from llm_recipes.infrastructure.storage.native import Native

from . import files


def _text(fields: dict[str, object], key: str) -> str:
    value = fields.get(key)
    if not isinstance(value, str) or not value:
        raise Problem(Reason.CHANGED, "Missing physical resource identity")
    return value


def _path(data: Path, record: Resource) -> Path:
    payload = document(record.payload.encode())
    if record.kind == Kind.ARTIFACT:
        return Path(_text(payload, "path"))
    if record.kind == Kind.RELEASE:
        return data / "bundles" / _text(payload, "sha256")
    if record.kind == Kind.REPORT:
        return data / "reports" / record.id.removeprefix("report:")
    if record.kind == Kind.CONVERSION and record.ownership:
        receipt = document(record.ownership.encode())
        try:
            name = UUID(_text(receipt, "operation")).hex
        except ValueError as exc:
            raise Problem(Reason.CHANGED, "Unknown conversion identity") from exc
        return data / "conversions" / name
    raise Problem(Reason.BLOCKED, "Not a managed storage item")


@dataclass(frozen=True)
class Physical:
    catalog: Catalog
    native: Native
    blobs: Blobs
    reports: Reports

    def _verify(self, record: Resource, path: Path) -> None:
        materials = self.native.images.materials
        if not record.ownership:
            raise Problem(Reason.BLOCKED, "Missing publication receipt; not owned")
        receipt = document(record.ownership.encode())
        if receipt.get("store") != self.catalog.identity:
            raise Problem(Reason.BLOCKED, "Storage belongs to another authority")
        match record.kind:
            case Kind.ARTIFACT:
                fields = document(record.payload.encode())
                file = local_file({**fields, "name": record.label, "ownership": "external"})
                expected = {**fields, "intent": _text(receipt, "intent"), "store": self.blobs.store}
                self.blobs.require_owned(file)
                if record.ownership != canonical(expected) or path != Path(file.path):
                    raise Problem(Reason.CHANGED, "Managed blob identity changed")
            case Kind.RELEASE:
                bundle = materials.release(record.id)
                if bundle.source != path or materials.bundles.ownership(bundle) != record.ownership:
                    raise Problem(Reason.CHANGED, "Published bundle differs from its receipt")
            case Kind.CONVERSION:
                if self.native.verify(record.id) != (record, path):
                    raise Problem(Reason.CHANGED, "Conversion receipt changed")
            case Kind.REPORT:
                if self.reports.show(record.id) != record:
                    raise Problem(Reason.CHANGED, "Report receipt changed")
            case _:
                raise Problem(Reason.BLOCKED, "No storage removal policy")

    def _protect(self, record: Resource, path: Path, proof: str, engine: Engine) -> None:
        objects = files.objects(self.blobs.root, path, proof)
        for kind in (Kind.ARTIFACT, Kind.CONVERSION, Kind.RELEASE, Kind.REPORT):
            for other in self.catalog.list(kind):
                if other.id == record.id:
                    continue
                candidate = _path(self.blobs.root, other)
                fields = document(other.payload.encode())
                if (
                    candidate.is_relative_to(path)
                    or path.is_relative_to(candidate)
                    or (fields.get("device"), fields.get("inode")) in objects
                ):
                    raise Problem(Reason.BLOCKED, f"Shared physical storage with {other.id}")
        self.native.images.docker.require_unused(engine, path=path, objects=objects)

    def plan(self, record: Resource, fields: Options) -> Step:
        images = self.native.images
        engine = images.docker.access()
        scope: Options = (*fields, ("engine", canonical(asdict(engine))))
        access = ("docker", engine.route)
        if record.kind == Kind.INSTANCE:
            payload = document(record.payload.encode())
            receipt = payload.get("receipt")
            if not isinstance(receipt, dict):
                raise Problem(Reason.BLOCKED, "Incomplete instance receipt")
            engine.require_scope(receipt.get("endpoint"), receipt.get("daemon"))
            container = _text(receipt, "container")
            identity = InstanceKey(engine.endpoint, engine.daemon, container)
            if record.id != identity.key or container in images.docker.inventory(engine):
                raise Problem(Reason.BLOCKED, f"Container still present or changed: {container}")
            return Step(
                CLEANUP, record.id, (*scope, ("container", container)), size=0, access=access
            )
        if record.kind == Kind.INSTALLATION:
            _, image = images.installation(record.id, engine)
            for item in self.catalog.list(Kind.INSTALLATION):
                if item.id != record.id and document(item.payload.encode()).get("image") == image:
                    raise Problem(Reason.BLOCKED, f"Shared image with installation {item.id}")
            images.docker.require_unused(engine, image=image)
            return Step(
                CLEANUP,
                record.id,
                (*scope, ("image", image)),
                access=(*access, "remove-image"),
            )
        path = _path(self.blobs.root, record)
        # Verify the ownership receipt after physical inspection. A substituted inventory
        # must not acquire authority from a previously verified object at this path.
        plan = files.inspect(self.blobs.root, path)
        self._verify(record, path)
        self._protect(record, path, plan.proof, engine)
        return Step(
            CLEANUP,
            record.id,
            (*scope, ("path", str(path)), ("inventory", plan.proof)),
            size=plan.size,
            access=(*access, "remove-storage"),
        )

    def remove(self, step: Step, intent: str, *, recover: bool) -> None:
        jobs = self.native.jobs
        docker = self.native.images.docker
        record = self.catalog.get(step.target)
        fields = dict(step.inputs)
        sent = recover
        if recover:
            jobs.guard_removal(intent, step)
        try:
            engine = docker.access()
            original = fields.get("engine")
            if not isinstance(original, str):
                raise Problem(Reason.INVALID, "Missing cleanup engine")
            expected = document(original.encode())
            engine.require_scope(expected.get("endpoint"), expected.get("daemon"))
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Cannot verify removal engine") from exc
        if not recover and step != self.plan(record, step.inputs[:4]):
            raise Problem(Reason.FAILED, "Physical removal target changed")

        def guard() -> None:
            nonlocal sent
            jobs.guard_removal(intent, step, dispatch=not sent)
            sent = True

        if record.kind == Kind.INSTALLATION:
            image = _text(document(record.payload.encode()), "image")
            if fields.get("image") != image:
                raise Problem(Reason.UNCERTAIN, "Image identity changed")
            if recover:
                try:
                    docker.confirm_absent(engine, image)
                except Problem as exc:
                    raise Problem(Reason.UNCERTAIN, "Image removal not confirmed") from exc
            else:
                docker.remove_image(engine, image, guard)
            return
        path = _path(self.blobs.root, record)
        proof = fields.get("inventory")
        if fields.get("path") != str(path) or not isinstance(proof, str):
            raise Problem(Reason.UNCERTAIN, "Storage scope changed")
        objects = files.objects(self.blobs.root, path, proof)

        def guard_storage() -> None:
            # A container can acquire a bind mount while the inventory is hashed.
            # Check the original path and approved inodes, including after quarantine.
            first = not sent
            guard()
            try:
                docker.require_unused(engine, path=path, objects=objects)
            except Problem as exc:
                reason = Reason.FAILED if first else Reason.UNCERTAIN
                raise Problem(reason, "Cannot exclude storage users") from exc

        if recover:
            try:
                self._protect(record, path, proof, engine)
            except Problem as exc:
                raise Problem(Reason.UNCERTAIN, "Cannot exclude storage users") from exc
        files.remove(self.blobs.root, path, proof, guard_storage, recover=recover)

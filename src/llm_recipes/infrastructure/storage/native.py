"""Private conversion stages. Publication is the immutable catalog receipt, not a pathname."""

import hashlib
import os
import stat
from dataclasses import asdict, dataclass
from pathlib import Path
from uuid import UUID

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.models import Variant
from llm_recipes.application.models.registration import publish_missing
from llm_recipes.application.runtimes.adapters import Select
from llm_recipes.application.runtimes.bundles import check_sha256
from llm_recipes.domain.contracts import Options, Problem, Reason, Scalar, canonical, digest
from llm_recipes.domain.json_input import document
from llm_recipes.domain.preparation import Output, Work
from llm_recipes.infrastructure.database.jobs import Jobs
from llm_recipes.infrastructure.docker.policy import Launch, Mount
from llm_recipes.infrastructure.docker.receipt import restore_launch
from llm_recipes.infrastructure.docker.views import capture, conversion_view
from llm_recipes.infrastructure.images.managed import ManagedImages
from llm_recipes.infrastructure.storage.projectors import conversion_input

_DIR = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _settings(fields: dict[str, Scalar], *, gpu: bool) -> Options:
    if not gpu:
        if "compat_bf16" not in fields or "conversion_settings" in fields:
            raise Problem(Reason.INVALID, "Invalid CPU conversion settings")
        compat = fields["compat_bf16"]
        if compat is None:
            return ()
        if not isinstance(compat, bool):
            raise Problem(Reason.INVALID, "Invalid BF16 conversion setting")
        return (("compat_bf16", compat),)
    raw = fields.get("conversion_settings")
    if not isinstance(raw, str) or "compat_bf16" in fields:
        raise Problem(Reason.INVALID, "Invalid GPU conversion settings")
    params = document(raw.encode())
    settings = tuple(
        (key, value) for key, value in params.items() if isinstance(value, str | int | float | None)
    )
    if len(settings) != len(params):
        raise Problem(Reason.INVALID, "Invalid conversion settings")
    return settings


def _inventory(root: Path, role: str, *, seal: bool) -> str:
    records: dict[str, tuple[int, int, int, str]] = {}
    expected = "projector.gguf" if role == "projector" else role

    def visit(parent: int, prefix: str, depth: int) -> None:
        try:
            names = sorted(os.listdir(parent))
        except OSError as exc:
            raise Problem(Reason.UNAVAILABLE, "Cannot list converter outputs") from exc
        if not depth and names != [expected]:
            raise Problem(Reason.INVALID, "Unexpected conversion inventory")
        if depth > 8 or not names:
            raise Problem(Reason.INVALID, "Invalid conversion directory")
        for name in names:
            if not name.isprintable() or len(records) >= 4096:
                raise Problem(Reason.INVALID, "Invalid conversion inventory")
            try:
                status = os.stat(name, dir_fd=parent, follow_symlinks=False)
            except OSError as exc:
                raise Problem(Reason.UNAVAILABLE, "Cannot inspect converter entry") from exc
            folder = stat.S_ISDIR(status.st_mode)
            if status.st_uid != os.getuid() or (
                not folder and (not stat.S_ISREG(status.st_mode) or status.st_nlink != 1)
            ):
                raise Problem(Reason.CHANGED, "Foreign or aliased conversion output")
            flags = _DIR if folder else os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            fd = os.open(name, flags, dir_fd=parent)
            try:
                if not os.path.samestat(status, os.fstat(fd)):
                    raise Problem(Reason.CHANGED, "Conversion entry changed")
                key = prefix + name
                if folder:
                    visit(fd, key + "/", depth + 1)
                mode = 0o500 if folder else 0o400
                if seal:
                    os.fchmod(fd, mode)
                    os.fsync(fd)
                before = os.fstat(fd)
                if stat.S_IMODE(before.st_mode) != mode:
                    raise Problem(Reason.CHANGED, "Unsealed conversion entry")
                proof = "directory"
                if not folder:
                    with os.fdopen(fd, "rb", closefd=False) as stream:
                        proof = hashlib.file_digest(stream, "sha256").hexdigest()
                after = os.stat(name, dir_fd=parent, follow_symlinks=False)
                if after.st_ctime_ns != before.st_ctime_ns or not os.path.samestat(before, after):
                    raise Problem(Reason.CHANGED, "Conversion entry changed while reading")
                records[key] = (after.st_dev, after.st_ino, after.st_ctime_ns, proof)
            finally:
                os.close(fd)
        try:
            if sorted(os.listdir(parent)) != names:
                raise Problem(Reason.CHANGED, "Conversion inventory changed")
        except OSError as exc:
            raise Problem(Reason.UNAVAILABLE, "Cannot recheck converter outputs") from exc

    fd = os.open(root, _DIR)
    try:
        visit(fd, "", 0)
        if seal:
            os.fchmod(fd, 0o500)
            os.fsync(fd)
        info = os.fstat(fd)
        if stat.S_IMODE(info.st_mode) != 0o500 or not os.path.samestat(info, root.lstat()):
            raise Problem(Reason.CHANGED, "Conversion root changed")
        return digest((info.st_dev, info.st_ino, info.st_ctime_ns, records))
    finally:
        os.close(fd)


@dataclass(frozen=True)
class Native:
    images: ManagedImages
    jobs: Jobs
    adapter: Select

    def _root(self, operation: str, *, create: bool = False) -> Path:
        if self.jobs.store.identity() != self.images.materials.models.store:
            raise Problem(Reason.CHANGED, "Different conversion authority")
        parent = self.jobs.store.roots.data / "conversions"
        if create:
            parent.mkdir(mode=0o700, exist_ok=True)
        meta = parent.lstat()
        if (
            not stat.S_ISDIR(meta.st_mode)
            or meta.st_uid != os.getuid()
            or stat.S_IMODE(meta.st_mode) != 0o700
            or parent.resolve() != parent
        ):
            raise Problem(Reason.CHANGED, "Expected private conversion directory")
        root = parent / UUID(operation).hex
        if create:
            root.mkdir(mode=0o700)
            fd = os.open(parent, _DIR)
            try:
                os.fsync(fd)
            finally:
                os.close(fd)
        return root

    def verify(self, key: str) -> tuple[Resource, Path]:
        record = self.images.materials.models.catalog.get(key)
        if record.kind != Kind.CONVERSION or not record.ownership:
            raise Problem(Reason.CHANGED, "Expected a managed conversion")
        receipt = document(record.ownership.encode())
        payload = document(record.payload.encode())
        if receipt.get("store") != self.images.materials.models.store:
            raise Problem(Reason.CHANGED, "Conversion store changed")
        try:
            root = self._root(str(receipt.get("operation")))
            proof = _inventory(root, record.label, seal=False)
        except FileNotFoundError as exc:
            raise Problem(Reason.CHANGED, "Published conversion missing") from exc
        except (OSError, ValueError) as exc:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect conversion") from exc
        if proof != payload.get("inventory"):
            raise Problem(Reason.CHANGED, "Published conversion changed")
        return record, root

    def inspect(self, work: Work) -> Output | None:
        try:
            record, _ = self.verify(work.step.target)
        except Problem as exc:
            if exc.reason == Reason.MISSING:
                return None
            raise
        if document(record.payload.encode()).get("producer") != work.identity:
            raise Problem(Reason.CHANGED, "Conversion producer changed")
        return Output(record.id, record.fingerprint, work.identity)

    def run(self, work: Work, intent: str, *, recover: bool = False) -> Output:
        step = work.step
        operation = UUID(intent).hex
        fields = dict(step.inputs)
        docker = self.images.docker
        materials = self.images.materials
        role = str(fields["role"])
        release = str(fields["release_id"])
        source, installation = work.inputs
        pin = fields.get("projector_pin")

        def resolve_source() -> Variant:
            if pin is None:
                return materials.variant(source.key)
            if not isinstance(pin, str) or role != "projector":
                raise Problem(Reason.CHANGED, "Unexpected projector pin")
            return conversion_input(materials.models, source, pin)

        try:
            if recover:
                saved = self.inspect(work)
                if saved:
                    return saved
            variant = resolve_source()
            bundle = materials.release(release)
            engine = docker.access()
            _, image = self.images.installation(installation.key, engine)
            if (
                (not recover and canonical(asdict(engine)) != fields["engine"])
                or bundle.sha256 != fields["bundle"]
                or image != "sha256:" + installation.proof
                or digest(asdict(variant)) != source.proof
            ):
                raise Problem(Reason.CHANGED, "Conversion inputs changed")
            adapter = self.adapter(bundle)
            convert = adapter.convert
            gpu = None
            if (role in adapter.gpu_conversions) != ("gpu" in step.access):
                raise Problem(Reason.CHANGED, "Conversion access changed")
            if "gpu" in step.access:
                devices = docker.gpus() if docker.gpus else ()
                selected = tuple(d for d in devices if d.claim == fields.get("device"))
                if len(selected) != 1 or canonical(asdict(selected[0])) != fields.get("gpu"):
                    raise Problem(Reason.CHANGED, "Conversion GPU changed")
                gpu = selected[0]
            if convert is None:
                raise Problem(Reason.UNSUPPORTED, "Runtime does not support conversion")
            settings = _settings(fields, gpu=gpu is not None)
            conversion, validate = convert(bundle, variant, role, settings)
            # The CPU recipe key binds fixed settings; only BF16 is configurable.
            settings_match = (
                canonical(dict(conversion.settings)) == fields["conversion_settings"]
                if gpu is not None
                else dict(conversion.settings).get("compat_bf16") is fields["compat_bf16"]
            )
            if (
                check_sha256(conversion.key) != fields["conversion"]
                or canonical(conversion.argv) != fields["argv"]
                or not settings_match
                or canonical(conversion.outputs) != fields["outputs"]
                or conversion.files != variant.files
            ):
                raise Problem(Reason.CHANGED, "Conversion recipe changed")
            root = self._root(operation, create=not recover)
            view = conversion_view(
                variant.files, bundle.source, self.jobs.store.roots.data, step.target
            )
            launch = Launch(
                "convert",
                operation,
                image,
                os.getuid(),
                os.getgid(),
                conversion.argv,
                capture(view, {step.target: root}),
                gpu,
            )
            if recover:
                journal = dict(self.jobs.launch(intent))
                original, command = restore_launch(
                    str(journal.get("engine")), str(journal.get("launch")), operation
                )
                engine.require_scope(original.endpoint, original.daemon)
                if command != launch or journal["engine"] != fields["engine"]:
                    raise Problem(Reason.CHANGED, "Conversion stage changed")
                creation = docker.recover(engine, launch)
                if journal.get("created") != creation.container:
                    raise Problem(Reason.UNCERTAIN, "Missing or different converter receipt")
            else:
                self.jobs.record_launch(intent, step, launch.step(engine).inputs)
                creation = docker.create(engine, launch)
                self.jobs.record_creation(
                    intent, step, launch.step(engine).inputs, creation.container
                )
        except (Problem, OSError) as exc:
            if recover or (isinstance(exc, Problem) and exc.reason == Reason.UNCERTAIN):
                raise Problem(
                    Reason.UNCERTAIN, "Verify converter identity and writer exit"
                ) from exc
            raise Problem(Reason.FAILED, "Cannot stage the approved conversion") from exc
        docker.convert(creation, recover=recover)
        try:
            if Mount.capture(root, "/output") != launch.mounts[-1]:
                raise Problem(Reason.CHANGED, "Converter stage replaced")
            proof = _inventory(root, role, seal=True)
            validate(root)
            if resolve_source() != variant or materials.release(release) != bundle:
                raise Problem(Reason.CHANGED, "Input changed during conversion")
        except (Problem, OSError) as exc:
            raise Problem(
                Reason.FAILED, "Converter exited without verified outputs", step.target
            ) from exc
        record = Resource(
            step.target,
            Kind.CONVERSION,
            role,
            canonical({"producer": work.identity, "inventory": proof, "recipe": conversion.key}),
            (
                ("installation", installation.key),
                ("source", str(pin) if pin is not None else source.key),
            ),
            canonical(
                {
                    "store": materials.models.store,
                    "operation": operation,
                    "container": creation.container,
                }
            ),
        )
        try:
            publish_missing(materials.models.catalog, (record,))
        except Problem as exc:
            raise Problem(Reason.UNCERTAIN, "Verify conversion publication") from exc
        return Output(record.id, record.fingerprint, work.identity)

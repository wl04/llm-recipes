"""Explicit offline BetterBench installation and read-only receipt verification."""

import hashlib
import os
import re
import sys
from collections.abc import Callable
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Protocol

from llm_recipes.application.contracts import Request
from llm_recipes.benchmarks.installation import files, wheels
from llm_recipes.benchmarks.installation.publication import Publication, stage_path
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
from llm_recipes.domain.json_input import document
from llm_recipes.infrastructure.processes import Runner

_OPERATION = "benchmark.install"
_UV = ("/usr/bin/uv", "--no-config", "--offline", "--no-cache", "--no-python-downloads")
_UV_VERSION = "0.11.20"
_HELP = ("run", "--no-update-check", "--help")
_SITE = "env/lib/python3.14/site-packages/"
_ENTRY = b"from betterbench.cli import main\nraise SystemExit(main())\n"
_FLAGS = {
    "--decode",
    "--quick",
    "--no-update-check",
    "--endpoint",
    "--model",
    "--out",
    "--max-model-len",
    "--categories",
    "--no-html",
    "--prefill",
    "--concurrency",
}


@dataclass(frozen=True)
class _Material:
    step: Step
    python: Path
    packages: dict[str, bytes]
    expected: dict[str, bytes]


def _receipt(material: _Material, intent: str, inventory: str) -> bytes:
    return canonical(
        {
            "intent": intent,
            "source": material.step.target,
            "publication": digest((asdict(material.step), intent, inventory)),
        }
    ).encode()


def _changed() -> Problem:
    return Problem(Reason.CHANGED, "BetterBench installation or approval does not match")


def _prefix(root: Path) -> tuple[str, ...]:
    bin_dir = root / "env/bin"
    return (str(bin_dir / "python"), "-I", "-B", str(bin_dir / "betterbench"))


class InstallationJournal(Protocol):
    def record_installation_stage(self, intent: str, step: Step, proof: str) -> None: ...
    def installation_stage(self, intent: str) -> str | None: ...


@dataclass(frozen=True, slots=True)
class Tool:
    data: Path
    store: str
    run: Runner
    journal: InstallationJournal
    cancelled: Callable[[], bool] = lambda: False

    @property
    def _root(self) -> Path:
        return self.data / "betterbench"

    def _authority(self) -> os.stat_result:
        if not self.store or not os.getuid() or os.geteuid() != os.getuid():
            raise Problem(Reason.DENIED, "Use an unprivileged launcher store")
        if (
            sys.implementation.name != "cpython"
            or sys.version_info[:2] != (3, 14)
            or sys.abiflags
            or os.uname().machine != "x86_64"
            or sys.platform != "linux"
        ):
            raise Problem(Reason.UNSUPPORTED, "BetterBench requires CPython 3.14 on Linux x86-64")
        return files.directory(self.data, private=True)

    def _material(self, target: str, *, published: bool) -> _Material:
        data = self._authority()
        source = files.absolute(target)
        if not published:
            try:
                self._root.lstat()
            except FileNotFoundError:
                pass
            else:
                raise Problem(Reason.CONFLICT, "BetterBench destination already exists")
            files.directory(source)
        location = self._root if published else source
        archives = {
            name: files.read(location / name, limit) for name, limit in wheels.LIMITS.items()
        }
        packages = wheels.verify(archives)
        # A sealed launcher uses its own copy; the tool belongs to the base installation.
        python = (Path(sys.base_prefix) / "bin/python3.14").resolve(strict=True)
        files.directory(python.parent)
        binary = files.read(python, 128 << 20, interpreter=True)
        version = sys.version.split()[0]
        config = (
            f"home = {python.parent}\ninclude-system-site-packages = false\nversion = {version}\n"
        ).encode()
        expected = {
            **archives,
            "env/bin/python": binary,
            "env/bin/betterbench": _ENTRY,
            "env/pyvenv.cfg": config,
            **{_SITE + name: body for name, body in packages.items()},
        }
        probes = _prefix(stage_path(self.data))
        step = Step(
            _OPERATION,
            target,
            (
                ("store", self.store),
                ("destination", str(self._root)),
                ("data_identity", f"{data.st_dev}:{data.st_ino}"),
                ("origin", f"https://github.com/GGZ14/BetterBench/tree/{wheels.REVISION}"),
                ("license", "Apache-2.0"),
                ("version", wheels.VERSION),
                ("tree_sha256", wheels.TREE),
                ("betterbench", str(source / wheels.TOOL)),
                ("betterbench_sha256", hashlib.sha256(archives[wheels.TOOL]).hexdigest()),
                ("numpy", str(source / wheels.NUMPY)),
                ("numpy_sha256", wheels.NUMPY_SHA256),
                ("python", str(python)),
                ("python_version", version),
                ("python_sha256", hashlib.sha256(binary).hexdigest()),
                ("installer", f"{_UV[0]} {_UV_VERSION}"),
                ("entrypoint_sha256", hashlib.sha256(_ENTRY).hexdigest()),
                ("effect", "Stage private venv, retain intent, publish wheels and receipt once"),
                ("probes", canonical(((*probes, "--version"), (*probes, *_HELP)))),
                ("policy", "offline; no index, source builds, extra dependencies or updates"),
                ("required_flags", canonical(sorted(_FLAGS))),
            ),
            size=sum(map(len, expected.values())),
            access=("local-files", "private-venv", "execute"),
        )
        return _Material(step, python, packages, expected)

    def plan(self, request: Request) -> Review:
        if request.operation != _OPERATION or request.options != ():
            raise Problem(Reason.INVALID, "Specify only the BetterBench wheel directory")
        try:
            step = self._material(request.target, published=False).step
        except FileNotFoundError as error:
            raise Problem(Reason.MISSING, "Missing BetterBench installation input") from error
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect BetterBench inputs") from error
        return Review(
            self.store,
            _OPERATION,
            request.target,
            (step,),
            (("request", "{}"),),
            ("benchmark:betterbench",),
            request.offline,
        )

    def _check_cancelled(self) -> None:
        if self.cancelled():
            raise Problem(Reason.FAILED, "BetterBench installation cancelled before publication")

    def _command(self, *argv: str) -> str:
        self._check_cancelled()
        result = self.run(argv)
        self._check_cancelled()
        if result.code:
            raise Problem(Reason.FAILED, "BetterBench installation command failed")
        return result.out.strip()

    def _require_current(self, material: _Material) -> None:
        data = self._authority()
        if f"{data.st_dev}:{data.st_ino}" != dict(material.step.inputs)["data_identity"]:
            raise _changed()
        files.directory(material.python.parent)
        if (
            files.read(material.python, 128 << 20, interpreter=True)
            != material.expected["env/bin/python"]
        ):
            raise _changed()

    def _stage(self, material: _Material, publication: Publication) -> None:
        root = publication.stage
        python = str(material.python)
        scratch = TemporaryDirectory(dir=root, delete=False)
        work = Path(scratch.name)
        identity = files.directory(work, private=True)
        venv, target = work / "venv", work / "packages"

        def require_scratch() -> None:
            publication.require_stage()
            if not os.path.samestat(identity, files.directory(work, private=True)):
                raise _changed()

        try:
            self._command(
                python, "-I", "-B", "-S", "-m", "venv", "--copies", "--without-pip", str(venv)
            )
            self._require_current(material)
            require_scratch()
            if (
                files.read(root / wheels.NUMPY, wheels.LIMITS[wheels.NUMPY])
                != material.expected[wheels.NUMPY]
            ):
                raise _changed()
            self._check_cancelled()
            wheels.stage_build(work / wheels.TOOL, material.packages)
            self._command(
                *_UV,
                "pip",
                "install",
                "--python",
                python,
                "--target",
                str(target),
                "--no-index",
                "--no-deps",
                "--only-binary",
                ":all:",
                "--link-mode",
                "copy",
                str(work / wheels.TOOL),
                str(root / wheels.NUMPY),
            )
            self._require_current(material)
            require_scratch()
            self._copy_verified(material, root, venv, target)
        finally:
            require_scratch()
            scratch.cleanup()

    def _copy_verified(self, material: _Material, root: Path, venv: Path, target: Path) -> None:
        parents = {parent for name in material.expected for parent in Path(name).parents}
        for parent in sorted(parents - {Path(".")}):
            self._check_cancelled()
            (root / parent).mkdir(mode=0o700)
        # Never publish generated scripts, startup hooks or uv's rewritten RECORD files.
        for name, body in material.expected.items():
            if name in wheels.LIMITS:
                continue
            if name == "env/bin/python":
                staged = venv / "bin/python"
            elif name.startswith(_SITE) and not name.endswith(".dist-info/RECORD"):
                staged = target / name.removeprefix(_SITE)
            else:
                staged = None
            if staged is not None and files.read(staged, len(body), staged=True) != body:
                raise _changed()
            self._check_cancelled()
            files.create(root, name, body)

    def _install(self, material: _Material, publication: Publication) -> bytes:
        version = self._command(*_UV, "--version")
        if not re.fullmatch(rf"uv {re.escape(_UV_VERSION)}(?: \([^()\n]+\))?", version):
            raise Problem(Reason.UNSUPPORTED, "Expected the pinned uv installer")
        self._require_current(material)
        self._check_cancelled()
        proof = publication.create()
        self.journal.record_installation_stage(publication.intent, material.step, proof)
        root = publication.stage
        for name in wheels.LIMITS:
            self._check_cancelled()
            files.create(root, name, material.expected[name])
        self._check_cancelled()
        self._stage(material, publication)
        before = files.inventory(root, material.expected)
        prefix = _prefix(root)
        if self._command(*prefix, "--version") != f"BetterBench {wheels.VERSION}":
            raise Problem(Reason.UNSUPPORTED, "Incompatible BetterBench version")
        publication.require_stage()
        if files.inventory(root, material.expected) != before:
            raise _changed()
        help_text = self._command(*prefix, *_HELP)
        if not _FLAGS.issubset(re.findall(r"--[\w-]+", help_text)):
            raise Problem(Reason.UNSUPPORTED, "Incompatible BetterBench run options")
        self._require_current(material)
        publication.require_stage()
        if files.inventory(root, material.expected) != before:
            raise _changed()
        receipt = _receipt(material, publication.intent, before)
        self._check_cancelled()
        files.create(root, "receipt.json", receipt)
        if files.inventory(root, {**material.expected, "receipt.json": receipt}) != before:
            raise _changed()
        publication.publish(self._check_cancelled)
        return receipt

    def _verify(self, step: Step | None = None, intent: str | None = None) -> bytes:
        self._authority()
        try:
            files.directory(self._root, private=True)
        except FileNotFoundError as error:
            raise Problem(Reason.MISSING, "BetterBench is not installed") from error
        raw = files.read(self._root / "receipt.json", 32768)
        try:
            record = document(raw, limit=32768)
        except Problem as error:
            raise _changed() from error
        source, operation = record.get("source"), record.get("intent")
        if (
            not isinstance(source, str)
            or not isinstance(operation, str)
            or not operation
            or (intent is not None and intent != operation)
        ):
            raise _changed()
        material = self._material(source, published=True)
        if step is not None and digest(asdict(step)) != digest(asdict(material.step)):
            raise _changed()
        inventory = files.inventory(self._root, {**material.expected, "receipt.json": raw})
        if raw != _receipt(material, operation, inventory):
            raise _changed()
        return raw

    def perform(self, step: Step, intent: str, *, recover: bool) -> Options:
        """Create once, or confirm the exact completed publication without replaying commands."""
        publication = None
        try:
            data = self._authority()
            inputs = dict(step.inputs)
            if (
                not isinstance(intent, str)
                or not intent
                or len(intent) > 128
                or step.kind != _OPERATION
                or inputs.get("store") != self.store
                or inputs.get("destination") != str(self._root)
                or inputs.get("data_identity") != f"{data.st_dev}:{data.st_ino}"
            ):
                raise _changed()
            proof = self.journal.installation_stage(intent) if recover else None
            publication = Publication(self._root, data, step, intent, proof)
            if recover:
                publication.require_destination()
                receipt = self._verify(step, intent)
            else:
                publication.require_fresh()
                material = self._material(step.target, published=False)
                if digest(asdict(step)) != digest(asdict(material.step)):
                    raise _changed()
                receipt = self._install(material, publication)
                if self._verify(step, intent) != receipt:
                    raise _changed()
        except (Problem, OSError, ValueError, RecursionError) as error:
            try:
                absent = publication is not None and publication.unpublished()
            except (Problem, OSError, ValueError) as failure:
                raise Problem(Reason.UNCERTAIN, "Cannot confirm BetterBench staging") from failure
            if not absent:
                raise Problem(Reason.UNCERTAIN, "Cannot confirm BetterBench publication") from error
            detail = "BetterBench installation failed before publication"
            if recover:
                detail = "BetterBench was not published"
            elif isinstance(error, Problem):
                detail = error.detail
            raise Problem(Reason.FAILED, detail) from error
        return (("installation", hashlib.sha256(receipt).hexdigest()), ("operation", intent))

    def inspect(self) -> tuple[tuple[str, ...], str]:
        """Verify every installed file before returning a runnable prefix and fingerprint."""
        try:
            receipt = self._verify()
        except FileNotFoundError as error:
            raise _changed() from error
        except (ValueError, RecursionError) as error:
            raise _changed() from error
        except OSError as error:
            raise Problem(Reason.UNAVAILABLE, "Cannot inspect BetterBench installation") from error
        return _prefix(self._root), hashlib.sha256(receipt).hexdigest()

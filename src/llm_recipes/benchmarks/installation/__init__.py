"""Explicit offline BetterBench installation and read-only receipt verification."""

import hashlib
import json
import os
import re
import sys
from dataclasses import asdict, dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from llm_recipes.application.contracts import Request
from llm_recipes.benchmarks.installation import files, wheels
from llm_recipes.domain.contracts import Options, Problem, Reason, Review, Step, canonical, digest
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


@dataclass(frozen=True, slots=True)
class Tool:
    data: Path
    store: str
    run: Runner

    @property
    def _root(self) -> Path:
        return self.data / "betterbench"

    @property
    def _prefix(self) -> tuple[str, ...]:
        bin_dir = self._root / "env/bin"
        return (str(bin_dir / "python"), "-I", "-B", str(bin_dir / "betterbench"))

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
        python = Path(sys.executable).resolve(strict=True)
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
                ("effect", "Stage local copies, create private venv, retain wheels and receipt"),
                ("probes", canonical(((*self._prefix, "--version"), (*self._prefix, *_HELP)))),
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

    def _command(self, *argv: str) -> str:
        result = self.run(argv)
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

    def _stage(self, material: _Material, work: Path) -> None:
        root = files.directory(self._root, private=True)
        python = str(material.python)
        venv, target = work / "venv", work / "packages"
        self._command(
            python, "-I", "-B", "-S", "-m", "venv", "--copies", "--without-pip", str(venv)
        )
        self._require_current(material)
        if not os.path.samestat(root, files.directory(self._root, private=True)):
            raise _changed()
        if (
            files.read(self._root / wheels.NUMPY, wheels.LIMITS[wheels.NUMPY])
            != material.expected[wheels.NUMPY]
        ):
            raise _changed()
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
            str(self._root / wheels.NUMPY),
        )
        self._require_current(material)
        if not os.path.samestat(root, files.directory(self._root, private=True)):
            raise _changed()
        parents = {parent for name in material.expected for parent in Path(name).parents}
        for parent in sorted(parents - {Path(".")}):
            (self._root / parent).mkdir(mode=0o700)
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
            files.create(self._root, name, body)

    def _install(self, material: _Material, intent: str) -> bytes:
        version = self._command(*_UV, "--version")
        if not re.fullmatch(rf"uv {re.escape(_UV_VERSION)}(?: \([^()\n]+\))?", version):
            raise Problem(Reason.UNSUPPORTED, "Expected the pinned uv installer")
        self._require_current(material)
        self._root.mkdir(mode=0o700)
        for name in wheels.LIMITS:
            files.create(self._root, name, material.expected[name])
        with TemporaryDirectory(dir=self._root) as work:
            self._stage(material, Path(work))
        before = files.inventory(self._root, material.expected)
        if self._command(*self._prefix, "--version") != f"BetterBench {wheels.VERSION}":
            raise Problem(Reason.UNSUPPORTED, "Incompatible BetterBench version")
        if files.inventory(self._root, material.expected) != before:
            raise _changed()
        help_text = self._command(*self._prefix, *_HELP)
        if not _FLAGS.issubset(re.findall(r"--[\w-]+", help_text)):
            raise Problem(Reason.UNSUPPORTED, "Incompatible BetterBench run options")
        if files.inventory(self._root, material.expected) != before:
            raise _changed()
        receipt = _receipt(material, intent, before)
        files.create(self._root, "receipt.json", receipt)
        return receipt

    def _verify(self, step: Step | None = None, intent: str | None = None) -> bytes:
        self._authority()
        try:
            files.directory(self._root, private=True)
        except FileNotFoundError as error:
            raise Problem(Reason.MISSING, "BetterBench is not installed") from error
        raw = files.read(self._root / "receipt.json", 32768)
        record = json.loads(raw)
        if (
            not isinstance(record, dict)
            or not isinstance(record.get("source"), str)
            or not isinstance(record.get("intent"), str)
            or not record["intent"]
            or (intent is not None and intent != record["intent"])
        ):
            raise _changed()
        material = self._material(record["source"], published=True)
        if step is not None and digest(asdict(step)) != digest(asdict(material.step)):
            raise _changed()
        inventory = files.inventory(self._root, {**material.expected, "receipt.json": raw})
        if raw != _receipt(material, record["intent"], inventory):
            raise _changed()
        return raw

    def perform(self, step: Step, intent: str, *, recover: bool) -> Options:
        """Create once, or confirm the exact completed publication without replaying commands."""
        try:
            if (
                not isinstance(intent, str)
                or not intent
                or len(intent) > 128
                or step.kind != _OPERATION
            ):
                raise _changed()
            if recover:
                receipt = self._verify(step, intent)
            else:
                material = self._material(step.target, published=False)
                if digest(asdict(step)) != digest(asdict(material.step)):
                    raise _changed()
                receipt = self._install(material, intent)
        except (Problem, OSError, ValueError, RecursionError) as error:
            if recover:
                raise Problem(Reason.UNCERTAIN, "Cannot confirm BetterBench publication") from error
            if isinstance(error, Problem):
                raise
            raise Problem(Reason.UNCERTAIN, "Cannot complete BetterBench installation") from error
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
        return self._prefix, hashlib.sha256(receipt).hexdigest()

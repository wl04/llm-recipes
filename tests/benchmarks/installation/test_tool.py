import base64
import hashlib
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from zipfile import ZipFile

import pytest

from llm_recipes.application.contracts import Request
from llm_recipes.benchmarks.betterbench import BetterBench
from llm_recipes.benchmarks.installation import Tool, wheels
from llm_recipes.domain.contracts import Problem, Reason, Step
from llm_recipes.infrastructure.processes import Result
from tests.benchmarks.test_betterbench import SERVICE

TOOL = "betterbench-26.12.1.1-py3-none-any.whl"
NUMPY = "numpy-2.5.5-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl"
INFO = "betterbench-26.12.1.1.dist-info"
VERSION = "BetterBench 26.12.1.1"
FLAGS = (
    "--decode --quick --no-update-check --endpoint --model --out --max-model-len "
    "--categories --no-html --prefill --concurrency"
)
METADATA = b"""Metadata-Version: 2.4
Name: betterbench
Version: 26.12.1.1
License-Expression: Apache-2.0
Requires-Python: >=3.10
Requires-Dist: numpy>=1.24
Provides-Extra: dev
Requires-Dist: pytest; extra == 'dev'
"""


def build(path: Path, additions: dict[str, bytes] | None = None) -> None:
    files = {
        "betterbench/cli.py": b"fixture",
        **{f"betterbench/{index}.txt": b"text" for index in range(24)},
        f"{INFO}/METADATA": METADATA,
        f"{INFO}/WHEEL": b"Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n",
        f"{INFO}/entry_points.txt": b"[console_scripts]\nbetterbench = betterbench.cli:main\n",
        f"{INFO}/licenses/LICENSE": b"Apache License",
        **(additions or {}),
    }
    record = ""
    with ZipFile(path, "w") as archive:
        for name, body in files.items():
            archive.writestr(name, body)
            encoded = base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=")
            record += f"{name},sha256={encoded.decode()},{len(body)}\n"
        archive.writestr(f"{INFO}/RECORD", record + f"{INFO}/RECORD,,\n")


@dataclass
class Commands:
    calls: list[tuple[str, ...]] = field(default_factory=list)
    version: str = VERSION
    uv: str = "uv 0.11.20 (x86_64-unknown-linux-gnu)"
    flags: str = FLAGS
    corrupt: bool = False
    mutate_after_version: bool = False
    unavailable: bool = False
    redirect: Path | None = None
    probed: dict[str, os.stat_result] = field(default_factory=dict)

    def __call__(self, argv: tuple[str, ...], *, foreground: bool = False) -> Result:
        assert not foreground
        self.calls.append(argv)
        if self.unavailable:
            raise Problem(Reason.MISSING, "Executable not installed")
        if argv[0] == "/usr/bin/uv":
            if "--version" in argv:
                if self.redirect is not None:
                    other = self.redirect.rename(self.redirect.with_name("other"))
                    self.redirect.symlink_to(other)
                return Result(0, self.uv)
            target = Path(argv[argv.index("--target") + 1])
            for arg in argv:
                if arg.endswith(".whl"):
                    with ZipFile(arg) as archive:
                        archive.extractall(target)
            (target / "betterbench").chmod(0o775)
            (target / "betterbench/cli.py").chmod(0o664)
            (target / "other.pth").write_bytes(b"not to be installed")
            if self.corrupt:
                (target / "betterbench/cli.py").write_bytes(b"mutated")
        elif "venv" in argv:
            assert {"--copies", "--without-pip", "-I"} <= set(argv)
            env = Path(argv[-1])
            (env / "bin").mkdir(parents=True)
            (env / "bin/python").write_bytes(Path(argv[0]).read_bytes())
        elif argv[-1] == "--version":
            self.probed = {path: Path(path).stat() for path in (argv[0], argv[3])}
            if self.mutate_after_version:
                Path(argv[3]).write_bytes(b"injected")
            return Result(0, self.version)
        else:
            assert argv[-3:] == ("run", "--no-update-check", "--help")
            return Result(0, self.flags)
        return Result(0)


@dataclass
class Journal:
    stages: dict[str, str] = field(default_factory=dict)

    def record_installation_stage(self, intent: str, step: Step, proof: str) -> None:
        assert step.kind == "benchmark.install"
        assert intent not in self.stages
        self.stages[intent] = proof

    def installation_stage(self, intent: str) -> str | None:
        return self.stages.get(intent)


@dataclass
class Case:
    tool: Tool
    request: Request
    run: Commands
    source: Path
    data: Path


@pytest.fixture
def case(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Case:
    source, data = tmp_path / "wheels", tmp_path / "data"
    source.mkdir(mode=0o700)
    data.mkdir(mode=0o700)
    build(source / TOOL)
    with ZipFile(source / NUMPY, "w") as archive:
        archive.writestr("numpy/__init__.py", b"fixture")
        archive.writestr("numpy.libs/lib.so", b"synthetic")
    for name in (TOOL, NUMPY):
        (source / name).chmod(0o600)
    python = tmp_path / "base/bin/python3.14"
    python.parent.parent.mkdir(mode=0o700)
    python.parent.mkdir(mode=0o700)
    python.write_bytes(b"not executable code")
    python.chmod(0o700)
    monkeypatch.setattr("sys.base_prefix", str(python.parent.parent))
    monkeypatch.setattr("sys.executable", str(python))
    monkeypatch.setattr(
        wheels, "TREE", "849145ad8e670157e82fd114df6228f7348582bb66d1018ebe037b037c3c73f4"
    )
    monkeypatch.setattr(
        wheels, "NUMPY_SHA256", hashlib.sha256((source / NUMPY).read_bytes()).hexdigest()
    )
    run = Commands()
    return Case(
        Tool(data, "store", run, Journal()),
        Request("benchmark.install", str(source)),
        run,
        source,
        data,
    )


def test_plan_binds_offline_material_without_side_effects_when_sources_valid(case: Case) -> None:
    review = case.tool.plan(case.request)

    assert review.facts == (("request", "{}"),)
    assert review.claims == ("benchmark:betterbench",)
    assert review.store == "store"
    assert not review.offline
    assert case.tool.plan(replace(case.request, offline=True)).offline
    (step,) = review.steps
    assert step.kind == "benchmark.install"
    assert step.target == str(case.source)
    assert "network" not in step.access
    assert dict(step.inputs)["version"] == "26.12.1.1"
    assert "--no-update-check" in str(dict(step.inputs)["probes"])
    for name in (TOOL, NUMPY):
        assert (
            hashlib.sha256((case.source / name).read_bytes()).hexdigest()
            in dict(step.inputs).values()
        )
    assert not case.run.calls
    assert not list(case.data.iterdir())


def test_inspect_preserves_verified_tool_across_launcher_upgrade_and_rollback(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    first, second = (case.data.parent / name / "env/bin/python" for name in ("first", "second"))
    for executable in (first, second):
        executable.parents[2].mkdir(mode=0o700)
        executable.parents[1].mkdir(mode=0o700)
        executable.parent.mkdir(mode=0o700)
        executable.write_bytes((case.data.parent / "base/bin/python3.14").read_bytes())
        executable.chmod(0o700)
    monkeypatch.setattr("sys.executable", str(first))
    (step,) = case.tool.plan(case.request).steps
    receipt = case.tool.perform(step, "operation", recover=False)
    provider = BetterBench(case.tool.inspect)
    plan = provider.plan(SERVICE, "quick")
    calls = case.run.calls.copy()

    for active in (second, first):
        monkeypatch.setattr("sys.executable", str(active))

        assert provider.plan(SERVICE, "quick") == plan
        assert case.tool.perform(step, "operation", recover=True) == receipt
        assert case.run.calls == calls


def test_perform_publishes_verified_prefix_and_recovers_without_sources_after_receipt(
    case: Case,
) -> None:
    (step,) = case.tool.plan(case.request).steps

    result = case.tool.perform(step, "operation", recover=False)
    case.source.rename(case.source.with_name("removed"))
    calls = case.run.calls.copy()
    prefix, fingerprint = case.tool.inspect()

    env = case.data / "betterbench/env"
    assert prefix == (str(env / "bin/python"), "-I", "-B", str(env / "bin/betterbench"))
    assert len(fingerprint) == 64
    assert fingerprint in dict(result).values()
    assert case.tool.perform(step, "operation", recover=True) == result
    assert case.run.calls == calls
    assert not any(path.is_symlink() for path in env.rglob("*"))
    assert not list(env.rglob("*.pth"))
    staged = calls[-2][:-1]
    assert staged != prefix
    assert calls[-2:] == [(*staged, "--version"), (*staged, "run", "--no-update-check", "--help")]
    for index in (0, 3):
        assert os.path.samestat(case.run.probed[staged[index]], Path(prefix[index]).stat())
    (install,) = [argv for argv in calls if "install" in argv]
    assert install[0] == "/usr/bin/uv"
    assert {
        "--no-config",
        "--no-cache",
        "--offline",
        "--no-index",
        "--no-deps",
        "--no-python-downloads",
    } <= set(install)
    assert install[install.index("--only-binary") + 1] == ":all:"
    assert install[install.index("--link-mode") + 1] == "copy"
    assert all(str(case.source) not in arg for arg in install)


@pytest.mark.parametrize("target", ["relative", "//ambiguous", "/tmp/../unknown", "https://token"])
def test_plan_refuses_ambiguous_input_when_target_not_canonical(case: Case, target: str) -> None:
    with pytest.raises(Problem):
        case.tool.plan(replace(case.request, target=target))


@pytest.mark.parametrize("options", [True, False])
def test_plan_refuses_request_when_operation_or_options_unexpected(
    case: Case, options: bool
) -> None:
    request = (
        replace(case.request, options=(("update", True),))
        if options
        else replace(case.request, operation="benchmark.run")
    )
    with pytest.raises(Problem):
        case.tool.plan(request)


@pytest.mark.parametrize(
    "change",
    [
        {"sitecustomize.py": b""},
        {"betterbench/cli.py": b"other"},
        {"betterbench/../cli.py": b""},
        {f"{INFO}/entry_points.txt": b"[console_scripts]\nbetterbench=wrong:main\n"},
        {f"{INFO}/extra.pth": b""},
        {f"{INFO}/METADATA": METADATA + b"Requires-Dist: other\n"},
        {f"{INFO}/METADATA": METADATA.replace(b"Apache-2.0", b"other")},
        {f"{INFO}/METADATA": METADATA.replace(b"26.12.1.1", b"0.0.0")},
    ],
)
def test_plan_refuses_content_before_dispatch_when_wheel_untrusted(
    case: Case, change: dict[str, bytes]
) -> None:
    build(case.source / TOOL, change)

    with pytest.raises(Problem):
        case.tool.plan(case.request)
    assert not case.run.calls


@pytest.mark.parametrize(
    "change", ["metadata", "numpy", "python", "alias", "step", "store", "data"]
)
def test_perform_refuses_before_dispatch_when_approval_stale(case: Case, change: str) -> None:
    (step,) = case.tool.plan(case.request).steps
    tool = case.tool
    if change == "metadata":
        build(case.source / TOOL, {f"{INFO}/licenses/LICENSE": b"other"})
    elif change == "numpy":
        (case.source / NUMPY).write_bytes(b"mutated")
    elif change == "python":
        (case.data.parent / "base/bin/python3.14").write_bytes(b"changed")
    elif change == "alias":
        (case.source / "alias").hardlink_to(case.source / TOOL)
    elif change == "step":
        step = replace(step, access=("network",))
    elif change == "store":
        tool = replace(case.tool, store="other")
    else:
        case.data.rename(case.data.with_name("old"))
        case.data.mkdir(mode=0o700)

    with pytest.raises(Problem):
        tool.perform(step, "operation", recover=False)
    assert not case.run.calls
    assert not list(case.data.iterdir())


@pytest.mark.parametrize("failure", ["version", "flags", "uv", "corrupt"])
def test_perform_withholds_receipt_and_never_replays_when_install_invalid(
    case: Case, failure: str
) -> None:
    (step,) = case.tool.plan(case.request).steps
    if failure == "version":
        case.run.version = "BetterBench 0.0.0 secret"
    elif failure == "flags":
        case.run.flags = FLAGS.replace("--quick", "--quicker")
    elif failure == "uv":
        case.run.uv = "uv 0.11.200"
    else:
        case.run.corrupt = True

    with pytest.raises(Problem) as error:
        case.tool.perform(step, "operation", recover=False)
    calls = case.run.calls.copy()
    assert error.value.reason == Reason.FAILED
    assert "secret" not in str(error.value)
    assert not (case.data / "betterbench").exists()
    if failure == "corrupt":
        assert not any("-B" in argv and "venv" not in argv for argv in calls)
    with pytest.raises(Problem) as missing:
        case.tool.inspect()
    assert missing.value.reason == Reason.MISSING
    with pytest.raises(Problem) as recovery:
        case.tool.perform(step, "operation", recover=True)
    assert recovery.value.reason == Reason.FAILED
    assert case.run.calls == calls
    fresh = replace(case.tool, run=Commands())
    (retry,) = fresh.plan(case.request).steps
    assert fresh.perform(retry, "retry", recover=False)


def test_inspect_reports_missing_and_recovery_confirms_failure_when_never_published(
    case: Case,
) -> None:
    (step,) = case.tool.plan(case.request).steps
    with pytest.raises(Problem) as missing:
        case.tool.inspect()
    with pytest.raises(Problem) as recovery:
        case.tool.perform(step, "operation", recover=True)
    assert missing.value.reason == Reason.MISSING
    assert recovery.value.reason == Reason.FAILED
    assert not case.run.calls


@pytest.mark.parametrize(
    "name",
    [
        "bin/python",
        "bin/betterbench",
        "lib/python3.14/site-packages/numpy/__init__.py",
        "lib/python3.14/site-packages/bad.pth",
        "bin/other",
    ],
)
def test_inspect_refuses_without_probe_when_installed_files_mutate(case: Case, name: str) -> None:
    (step,) = case.tool.plan(case.request).steps
    case.tool.perform(step, "operation", recover=False)
    calls = case.run.calls.copy()
    path = case.data / "betterbench/env" / name
    path.write_bytes(b"unexpected")

    with pytest.raises(Problem):
        case.tool.inspect()
    with pytest.raises(Problem):
        case.tool.perform(step, "operation", recover=True)
    assert case.run.calls == calls


@pytest.mark.parametrize(
    "change", ["intent", "store", "alias", "link", "permissions", "root", "receipt", "forged"]
)
def test_recovery_refuses_when_ownership_no_longer_proven(case: Case, change: str) -> None:
    (step,) = case.tool.plan(case.request).steps
    case.tool.perform(step, "operation", recover=False)
    root = case.data / "betterbench"
    calls = case.run.calls.copy()
    tool, intent = case.tool, "operation"
    if change == "intent":
        intent = "other"
    elif change == "store":
        tool = replace(case.tool, store="other")
    elif change == "alias":
        (case.data / "alias").hardlink_to(root / "env/bin/python")
    elif change == "link":
        python = root / "env/bin/python"
        python.unlink()
        python.symlink_to(case.data.parent / "base/bin/python3.14")
    elif change == "forged":
        intent = "other"
        receipt = root / "receipt.json"
        receipt.write_bytes(receipt.read_bytes().replace(b"operation", b"other"))
    elif change == "permissions":
        root.chmod(0o755)
    elif change == "root":
        root.rename(case.data / "old")
        root.symlink_to(case.data / "old")
    else:
        (root / "receipt.json").write_bytes(b"{}")

    with pytest.raises(Problem) as error:
        tool.perform(step, intent, recover=True)
    assert error.value.reason == Reason.UNCERTAIN
    if change != "intent":
        with pytest.raises(Problem):
            tool.inspect()
    with pytest.raises(Problem):
        tool.perform(step, intent, recover=False)
    assert case.run.calls == calls


def test_perform_stops_before_help_when_version_probe_changes_entrypoint(case: Case) -> None:
    (step,) = case.tool.plan(case.request).steps
    case.run.mutate_after_version = True

    with pytest.raises(Problem):
        case.tool.perform(step, "operation", recover=False)
    assert case.run.calls[-1][-1] == "--version"


def test_perform_leaves_destination_absent_when_uv_unavailable(case: Case) -> None:
    (step,) = case.tool.plan(case.request).steps
    case.run.unavailable = True

    with pytest.raises(Problem) as error:
        case.tool.perform(step, "operation", recover=False)
    assert error.value.reason == Reason.FAILED
    assert not list(case.data.iterdir())


def test_plan_accepts_pinned_dependency_when_zip_contains_explicit_directories(
    case: Case, monkeypatch: pytest.MonkeyPatch
) -> None:
    with ZipFile(case.source / NUMPY, "a") as archive:
        archive.mkdir("numpy/")
    monkeypatch.setattr(
        wheels, "NUMPY_SHA256", hashlib.sha256((case.source / NUMPY).read_bytes()).hexdigest()
    )

    review = case.tool.plan(case.request)
    assert len(review.steps) == 1


@pytest.mark.parametrize(
    "change", ["missing", "alias", "symlink", "mode", "garbage", "root", "directory", "platform"]
)
def test_plan_refuses_unsafe_inputs_before_dispatch_when_source_not_usable(
    case: Case, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    name = case.source / TOOL
    if change == "missing":
        name.unlink()
    elif change == "alias":
        (case.source / "alias").hardlink_to(name)
    elif change == "symlink":
        moved = name.rename(case.source / "moved")
        name.symlink_to(moved)
    elif change == "mode":
        name.chmod(0o666)
    elif change == "garbage":
        name.write_bytes(b"not an archive")
    elif change == "root":
        monkeypatch.setattr("os.geteuid", lambda: 0)
    elif change == "platform":
        monkeypatch.setattr("sys.abiflags", "t")
    else:
        moved = case.source.rename(case.source.with_name("moved"))
        case.source.symlink_to(moved)

    with pytest.raises(Problem):
        case.tool.plan(case.request)
    assert not case.run.calls


def test_perform_refuses_before_write_when_data_redirected_after_installer_probe(
    case: Case,
) -> None:
    (step,) = case.tool.plan(case.request).steps
    case.run.redirect = case.data

    with pytest.raises(Problem) as error:
        case.tool.perform(step, "operation", recover=False)
    assert error.value.reason == Reason.UNCERTAIN
    assert not list(case.data.iterdir())

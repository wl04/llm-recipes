import subprocess
import sys
from pathlib import Path
from textwrap import dedent

import pytest
from lifecycle_locks import build_guard, file_guard


def test_build_guard_refuses_overlap_for_same_image(tmp_path: Path) -> None:
    with (
        build_guard(tmp_path, "example:pinned"),
        pytest.raises(ValueError, match="busy"),
        build_guard(tmp_path, "example:pinned"),
    ):
        pytest.fail("Conflicting build admitted")


def test_build_guard_allows_independent_images_under_shared_installation(tmp_path: Path) -> None:
    with build_guard(tmp_path, "example:first"):
        with build_guard(tmp_path, "example:second") as descriptors:
            assert len(descriptors) == 2
        with (
            pytest.raises(ValueError, match="busy"),
            file_guard(tmp_path / ".install.lock", exclusive=True),
        ):
            pytest.fail("Installation admitted")


def test_file_guard_preserves_exclusion_while_child_holds_inherited_descriptor(
    tmp_path: Path,
) -> None:
    lock = tmp_path / "operation.lock"
    with file_guard(lock, exclusive=True) as descriptor:
        child = subprocess.Popen(
            [sys.executable, "-c", "import sys; sys.stdin.readline()"],
            stdin=subprocess.PIPE,
            text=True,
            pass_fds=(descriptor,),
        )
    try:
        with pytest.raises(ValueError, match="busy"), file_guard(lock, exclusive=True):
            pytest.fail("Child guard released prematurely")
    finally:
        try:
            child.communicate("\n", timeout=5)
        except subprocess.TimeoutExpired:
            child.kill()
            child.wait(timeout=5)
            raise

    assert child.returncode == 0
    with file_guard(lock, exclusive=True):
        pass


def test_file_guard_rejects_redirected_parent_without_creating_external_directories(
    tmp_path: Path,
) -> None:
    external = tmp_path / "external"
    external.mkdir()
    (tmp_path / "redirected").symlink_to(external, target_is_directory=True)

    with (
        pytest.raises(ValueError, match="Redirected"),
        file_guard(tmp_path / "redirected/nested/operation.lock", exclusive=True),
    ):
        pytest.fail("Redirected guard acquired")

    assert list(external.iterdir()) == []


@pytest.mark.parametrize(
    "alias", ["example:latest", "docker.io/library/example:latest", "index.docker.io/example"]
)
def test_build_guard_refuses_overlap_for_default_registry_aliases(
    tmp_path: Path, alias: str
) -> None:
    with (
        build_guard(tmp_path, "example"),
        pytest.raises(ValueError, match="busy"),
        build_guard(tmp_path, alias),
    ):
        pytest.fail("Alias bypassed image exclusion")


def test_run_trial_process_preserves_exclusive_data_guard_when_writer_inherits_descriptor(
    tmp_path: Path,
) -> None:
    from lifecycle_locks import data_guard, data_root_identity
    from trial_process import retain_trial_guards, run_trial_process

    scripts = Path(__file__).resolve().parents[1] / "scripts"
    child = dedent("""\
        import sys
        from pathlib import Path
        from unittest.mock import patch
        from writer_intents import run_direct_writer

        class GuardAcquired(Exception):
            pass

        with patch('writer_intents.require_no_interrupted_jobs', side_effect=GuardAcquired):
            try:
                run_direct_writer(Path(sys.argv[1]), 'recipe', lambda _: [])
            except GuardAcquired:
                pass
            else:
                raise AssertionError('writer did not enter the guarded operation')
        """)

    with data_guard(tmp_path, exclusive=True) as descriptor, retain_trial_guards(descriptor):
        identity = data_root_identity(tmp_path)
        environment = {
            "PYTHONPATH": str(scripts),
            "LLM_RECIPES_TRIAL_DATA_GUARD": ":".join(map(str, (descriptor, *identity))),
        }
        run_trial_process(
            [sys.executable, "-c", child, str(tmp_path)], env=environment, child_fds=(descriptor,)
        )
        with pytest.raises(ValueError, match="busy"), data_guard(tmp_path, exclusive=False):
            pytest.fail("Inherited writer dropped the parent's exclusive lock")

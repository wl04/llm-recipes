import io
import json
import re
import shutil
import subprocess
import urllib.request
from pathlib import Path
from unittest.mock import Mock

import build_runtime
import comfyui_upgrade
import pytest
import runtime_build_plan as builds
import upgrade_runtime
import upgrade_strata
from test_exllamav3_release import exllamav3_archive, source_archive
from upstream_release import IncompatibleRelease


@pytest.fixture
def runtime_checkout(tmp_path: Path) -> Path:
    source = tmp_path / "source"
    shutil.copytree(build_runtime.ROOT / "runtimes", source / "runtimes")
    subprocess.run(["git", "init", "-q", str(source)], check=True)
    subprocess.run(["git", "-C", str(source), "add", "runtimes"], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(source),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.com",
            "commit",
            "-qm",
            "runtime inputs",
        ],
        check=True,
    )
    return source


@pytest.mark.parametrize(
    ("family", "release"),
    [
        ("comfyui", "v0.46.0-rocm10.2.0-torch2.15.0"),
        ("exllamav3-tabbyapi", "v1.6.6-tabby-8f92fac5"),
        ("strata", "default"),
    ],
)
def test_plan_tracks_exact_release_without_recipe_or_prefix(
    runtime_checkout: Path, family: str, release: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    prefix = runtime_checkout.parent / "prefix"
    monkeypatch.setattr(upgrade_runtime, "stable_release_tags", lambda _: pytest.fail("network"))
    monkeypatch.setattr(build_runtime, "gpu_groups", lambda: pytest.fail("GPU"))
    monkeypatch.setattr(build_runtime, "discover_recipes", lambda *_: pytest.fail("recipes"))

    plan = builds.plan_exact_build(runtime_checkout, prefix, family, release, max_jobs=2)
    reopened = builds.RuntimeBuildPlan.from_json(plan.to_json())

    assert reopened == plan
    assert plan.variant == release
    assert plan.max_jobs == 2
    assert "@sha256:" in plan.base_image
    assert not prefix.exists()
    assert not (runtime_checkout / "recipes").exists()


def test_plan_rejects_installed_snapshot_bound_to_another_worktree(runtime_checkout: Path) -> None:
    prefix = runtime_checkout.parent / "prefix"
    app = prefix / "app"
    app.mkdir(parents=True)
    identity = builds.source_identity(runtime_checkout)
    (app / "VERSION").write_text(
        json.dumps(
            {
                "repo_commit": identity.commit,
                "repo_dirty": False,
                "trial_registry": str(identity.registry),
                "source_checkout": str(runtime_checkout.parent),
            }
        )
    )

    with pytest.raises(ValueError, match="installed source"):
        builds.plan_exact_build(runtime_checkout, prefix, "strata", "default")


def test_validate_rejects_changed_docker_inputs_after_preview(runtime_checkout: Path) -> None:
    plan = builds.plan_exact_build(
        runtime_checkout, runtime_checkout.parent / "prefix", "strata", "default"
    )
    dockerfile = runtime_checkout / "runtimes/strata/container/Dockerfile"
    dockerfile.write_bytes(dockerfile.read_bytes() + b"\n# different\n")

    with pytest.raises(ValueError, match="build inputs"):
        builds.validate_runtime_build(plan)


def test_latest_falls_back_only_for_explicit_incompatibility_in_strata(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_runtime, "stable_release_tags", lambda _: ("v3.1.0", "v3.0.0"))
    monkeypatch.setattr(
        upgrade_runtime,
        "registry_tags",
        lambda *_: [
            {
                "name": "10.2.0-full",
                "images": [
                    {"os": "linux", "architecture": "amd64", "digest": "sha256:" + "1" * 64}
                ],
            }
        ],
    )
    inspected = []

    def release(
        tag: str, requirements: dict[str, object], options: dict[str, object]
    ) -> tuple[str, str, str]:
        assert not requirements
        assert isinstance(options, dict)
        inspected.append(tag)
        if tag == "v3.1.0":
            raise IncompatibleRelease("missing engine target")
        return "b" * 40, "c" * 64, "3.0.0"

    monkeypatch.setattr(upgrade_strata, "release", release)
    prefix = runtime_checkout.parent / "prefix"

    plan = builds.plan_latest_build(runtime_checkout, prefix, "strata", "v0.2.21")

    assert plan.variant == "v0.2.21"
    assert plan.release.startswith("v3.0.0-rocm10.2.0-")
    assert plan.rejected_releases == ("v3.1.0: missing engine target",)
    assert inspected == ["v3.1.0", "v3.0.0"]
    assert not prefix.exists()


def test_latest_propagates_metadata_errors_instead_of_trying_an_older_release(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_runtime, "stable_release_tags", lambda _: ("v3.1.0", "v3.0.0"))
    upstream = Mock(side_effect=ValueError("truncated registry response"))
    monkeypatch.setattr(upgrade_runtime, "registry_tags", upstream)

    with pytest.raises(ValueError, match="truncated registry response"):
        builds.plan_latest_build(
            runtime_checkout, runtime_checkout.parent / "prefix", "strata", "default"
        )

    assert upstream.call_count == 1


def test_latest_holds_tabby_source_and_torch_when_requested(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_runtime, "stable_release_tags", lambda _: ("v2.0.0",))
    baseline = "v1.6.7-rocm10.2.0-torch2.15.0-0558956e92e6"
    monkeypatch.setattr(
        upgrade_runtime,
        "registry_tags",
        lambda *_: [
            {
                "name": f"rocm10.2.0_ubuntu24.04_py3.12_pytorch_release_{torch}",
                "images": [
                    {"os": "linux", "architecture": "amd64", "digest": "sha256:" + "1" * 64}
                ],
            }
            for torch in ("2.15.0", "2.16.0")
        ],
    )
    monkeypatch.setattr(upgrade_strata, "resolve_revision", lambda *_: "b" * 40)
    monkeypatch.setattr(
        urllib.request, "urlopen", lambda *_args, **_kwargs: io.BytesIO(exllamav3_archive())
    )

    plan = builds.plan_latest_build(
        runtime_checkout,
        runtime_checkout.parent / "prefix",
        "exllamav3-tabbyapi",
        baseline,
        pytorch="current",
    )

    assert plan.release.startswith("v2.0.0-rocm10.2.0-torch2.15.0-")
    assert "tabbyAPI" in plan.held_components
    assert "torch_version" in plan.held_components


def test_latest_captures_generated_comfyui_dependency_bytes_without_persistent_files(
    runtime_checkout: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_runtime, "stable_release_tags", lambda _: ("v0.55.0", "v0.54.0"))
    monkeypatch.setattr(
        upgrade_strata, "resolve_revision", lambda _, tag: ("b" if tag == "v0.55.0" else "c") * 40
    )
    monkeypatch.setattr(
        comfyui_upgrade,
        "source_requirements",
        lambda revision: (
            "a" * 64,
            "torch>=3.0\n" if revision.startswith("b") else "torch\ntorchvision\nexample==2.0\n",
        ),
    )
    compiled = "example==2.0 --hash=sha256:" + "f" * 64 + "\n"
    monkeypatch.setattr(comfyui_upgrade, "compile_wheels", lambda *_: (compiled, "uv test"))
    prefix = runtime_checkout.parent / "prefix"

    plan = builds.plan_latest_build(runtime_checkout, prefix, "comfyui", "default")

    assert plan.release.startswith("v0.54.0-")
    assert plan.rejected_releases[0].startswith("v0.55.0:")
    assert "base_image" in plan.held_components
    assert (
        next(i.contents for i in plan.inputs if i.relative == "requirements.lock")
        == compiled.encode()
    )
    assert builds.RuntimeBuildPlan.from_json(plan.to_json()) == plan
    assert not prefix.exists()


def test_latest_orders_stable_release_metadata_by_version(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(
        upgrade_runtime,
        "read_upstream_json",
        lambda _: [
            {"tag_name": "v2.9.5", "draft": False, "prerelease": False},
            {"tag_name": "v3.0.0", "draft": True, "prerelease": False},
            {"tag_name": "v2.11.0", "draft": False, "prerelease": False},
            {"tag_name": "v2.12.0", "draft": False, "prerelease": True},
        ],
    )

    assert upgrade_runtime.stable_release_tags("strata") == ("v2.11.0", "v2.9.5")


def test_plan_rejects_a_modified_displayed_preview(runtime_checkout: Path) -> None:
    plan = builds.plan_exact_build(
        runtime_checkout, runtime_checkout.parent / "prefix", "strata", "default"
    )
    saved = json.loads(plan.to_json())
    saved["review"]["base_image"] = "an-unreviewed-base"

    with pytest.raises(ValueError, match="approval does not match"):
        builds.RuntimeBuildPlan.from_json(json.dumps(saved).encode())


@pytest.fixture
def exllamav3_upstream(monkeypatch: pytest.MonkeyPatch) -> Mock:
    monkeypatch.setattr(upgrade_runtime, "stable_release_tags", lambda _: ("v2.1.0", "v2.0.0"))
    monkeypatch.setattr(
        upgrade_runtime,
        "registry_tags",
        lambda *_: [
            {
                "name": "rocm10.2.0_ubuntu24.04_py3.12_pytorch_release_2.15.0",
                "images": [
                    {"os": "linux", "architecture": "amd64", "digest": "sha256:" + "1" * 64}
                ],
            }
        ],
    )
    monkeypatch.setattr(
        upgrade_strata, "resolve_revision", lambda _, tag: ("a" if tag == "v2.1.0" else "b") * 40
    )
    downloads = Mock()
    monkeypatch.setattr(urllib.request, "urlopen", downloads)
    return downloads


@pytest.mark.parametrize(
    ("newest", "constraint"),
    [
        (exllamav3_archive(python=">=3.13"), "Python"),
        (exllamav3_archive(torch="torch>=2.16.0"), "Torch"),
    ],
)
def test_latest_skips_statically_incompatible_exllamav3_source(
    runtime_checkout: Path, exllamav3_upstream: Mock, newest: bytes, constraint: str
) -> None:
    exllamav3_upstream.side_effect = [io.BytesIO(newest), io.BytesIO(exllamav3_archive())]

    plan = builds.plan_latest_build(
        runtime_checkout, runtime_checkout.parent / "prefix", "exllamav3-tabbyapi", "default"
    )

    assert plan.release.startswith("v2.0.0-")
    assert len(plan.rejected_releases) == 1
    assert plan.rejected_releases[0].startswith("v2.1.0:")
    assert constraint in plan.rejected_releases[0]
    assert exllamav3_upstream.call_count == 2


@pytest.mark.parametrize(
    ("newest", "message"),
    [
        (b"archive", "Invalid ExLlamaV3 source archive"),
        (exllamav3_archive()[:-3], "Invalid ExLlamaV3 source archive"),
        (exllamav3_archive(python="~=3.12"), "Unsupported ExLlamaV3 Python constraint"),
        (exllamav3_archive(python=">=3.12.2"), "Cannot verify ExLlamaV3 Python constraint"),
    ],
)
def test_latest_stops_when_exllamav3_source_cannot_be_verified(
    runtime_checkout: Path, exllamav3_upstream: Mock, newest: bytes, message: str
) -> None:
    exllamav3_upstream.side_effect = [io.BytesIO(newest), io.BytesIO(exllamav3_archive())]

    with pytest.raises(ValueError, match=message):
        builds.plan_latest_build(
            runtime_checkout, runtime_checkout.parent / "prefix", "exllamav3-tabbyapi", "default"
        )

    assert exllamav3_upstream.call_count == 1


@pytest.mark.parametrize(
    ("newest", "section"),
    [
        pytest.param(
            exllamav3_archive(python=">=3.13", build_requires=("setuptools=>77",)),
            "build-system.requires",
            id="build-requirements",
        ),
        pytest.param(
            exllamav3_archive(python=">=3.13", dependencies=("rich=>1",)),
            "project.dependencies",
            id="project-dependencies",
        ),
        pytest.param(
            exllamav3_archive(python=">=3.13", eval_requires=("human_eval=>1",)),
            "project.optional-dependencies.eval",
            id="optional-dependencies",
        ),
        pytest.param(
            source_archive(
                {
                    "setup.py": (
                        "from setuptools import setup\n"
                        "setup(name='exllamav3', python_requires='>=3.13', "
                        "install_requires=['torch>=2.6'], setup_requires=['wheel=>1'])\n"
                    ),
                    "exllamav3/__init__.py": "",
                }
            ),
            "setup.py setup_requires",
            id="legacy-build-requirements",
        ),
    ],
)
def test_latest_aborts_without_fallback_when_python_incompatible_release_has_malformed_requirements(
    runtime_checkout: Path, exllamav3_upstream: Mock, newest: bytes, section: str
) -> None:
    exllamav3_upstream.side_effect = [io.BytesIO(newest), io.BytesIO(exllamav3_archive())]

    with pytest.raises(ValueError, match=re.escape(section)):
        builds.plan_latest_build(
            runtime_checkout, runtime_checkout.parent / "prefix", "exllamav3-tabbyapi", "default"
        )

    assert exllamav3_upstream.call_count == 1

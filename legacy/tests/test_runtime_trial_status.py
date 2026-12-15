import hashlib
import json
import os
import tempfile
from pathlib import Path
from unittest.mock import Mock

import comfyui_smoke
import launch
import model_smoke
import prepare_comfyui_models
import pytest
import runtime_build_jobs as jobs
import runtime_trial_cli
import upgrade_runtime
import upgrade_strata
from check_comfyui import load_checkpoint
from doctor import STRATA_DRAFT_FILES, STRATA_PACK_FILES, read_json
from launcher import Recipe, discover_recipes
from lifecycle_locks import file_guard
from model_artifacts import (
    source_bundle,
    strata_mtp_cache,
    strata_pack_path,
    strata_weight_sources,
)
from runtime_trial_status import TrialHandoff, inspect_trial_handoff, trial_recipes
from strata_mtp_pin import Q2_EXPERT_BYTES
from test_runtime_build_jobs import DockerBuild
from test_runtime_trial_cli import COMFY_RELEASE, RECIPES, InstalledCandidate, interrupt_attach
from test_runtime_trial_cli import candidate as candidate
from test_runtime_trial_cli import runtime_checkout as runtime_checkout
from test_strata_mtp_source import write_source

COMFYUI_FINGERPRINT = comfyui_smoke.fingerprint
STRATA_FINGERPRINT = model_smoke.fingerprint


def handoff(
    candidate: InstalledCandidate, recipe: str = RECIPES[0], models: Path | None = None
) -> TrialHandoff:
    return inspect_trial_handoff(
        candidate.prefix / "app",
        jobs.BuildScope(candidate.source, candidate.prefix),
        candidate.result.identifier,
        recipe,
        candidate.models if models is None else models,
    )


def command(
    candidate: InstalledCandidate, action: str, recipe: str = RECIPES[0]
) -> tuple[str, ...]:
    return (str(candidate.prefix / "bin/llm-recipes"), *candidate.command(recipe, action))


def snapshot(root: Path) -> dict[Path, tuple[int, int, int]]:
    return {
        path.relative_to(root): (info.st_mode, info.st_size, info.st_mtime_ns)
        for path in root.rglob("*")
        if (info := path.lstat())
    }


@pytest.fixture
def prohibit_trial_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    forbidden = Mock(side_effect=AssertionError("handoff must not execute trial operations"))
    monkeypatch.setattr(jobs, "_inspect_result", forbidden)
    monkeypatch.setattr(runtime_trial_cli, "refresh_sudo_ticket", forbidden)
    monkeypatch.setattr(upgrade_strata, "worktree", forbidden)
    monkeypatch.setattr(upgrade_strata, "stage_files", forbidden)
    monkeypatch.setattr(upgrade_strata, "docker_query", forbidden)


def test_trial_recipes_lists_canonical_family_when_build_succeeded(
    candidate: InstalledCandidate,
) -> None:
    assert (
        trial_recipes(
            candidate.prefix / "app",
            jobs.BuildScope(candidate.source, candidate.prefix),
            candidate.result.identifier,
        )
        == RECIPES
    )


def test_trial_recipes_rejects_job_when_build_failed(
    candidate: InstalledCandidate,
) -> None:
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    plan, _ = jobs.read_runtime_build(scope, candidate.result.identifier)
    approved = jobs.approve_runtime_build(plan)
    docker = DockerBuild(exit_code=3)
    result = jobs.run_runtime_build(
        scope, approved.identifier, run=docker.run, capture=docker.capture
    )
    assert result.state == "failed"

    with pytest.raises(ValueError, match="no successful immutable result"):
        trial_recipes(candidate.prefix / "app", scope, result.identifier)


@pytest.mark.parametrize("redirect_temp", [False, True])
def test_trial_handoff_offers_fresh_verification_when_installation_stamp_changes(
    candidate: InstalledCandidate,
    prohibit_trial_execution: None,
    monkeypatch: pytest.MonkeyPatch,
    redirect_temp: bool,
) -> None:
    app = candidate.prefix / "app"
    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    stamp = app / "VERSION"
    stamp.write_bytes(stamp.read_bytes() + b"\n")
    if redirect_temp:
        actual_temp = candidate.source.parent / "temp"
        actual_temp.mkdir()
        alias = candidate.source.parent / "temp alias"
        alias.symlink_to(actual_temp, target_is_directory=True)
        monkeypatch.setattr(tempfile, "tempdir", str(alias))

    report = handoff(candidate)

    assert trial_recipes(app, scope, candidate.result.identifier) == RECIPES
    assert report.adopt_command is None
    assert report.verify_command is not None
    assert report.verify_command[-3:-1] == (
        "--verification-stamp",
        hashlib.sha256(stamp.read_bytes()).hexdigest(),
    )
    assert report.verify_command[-1] == "attach"
    assert "fresh verification" in report.status.lower()
    assert candidate.states() == {}


@pytest.mark.parametrize("candidate", ["checkout-only"], indirect=True)
def test_trial_handoff_starts_fresh_after_reinstall_of_a_checkout_only_build(
    candidate: InstalledCandidate, capsys: pytest.CaptureFixture[str]
) -> None:
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    stamp = candidate.prefix / "app/VERSION"
    stamp.write_bytes(stamp.read_bytes() + b"\n")
    scope = ["--source", str(candidate.source), "--prefix", str(candidate.prefix)]
    assert launch.main(["build-runtime", *scope, "status", candidate.result.identifier]) == 0
    assert "open Runtimes → Build jobs" in capsys.readouterr().err

    report = handoff(candidate)

    assert report.verify_command is not None
    assert report.verify_command[-1] == "attach"
    assert report.existing_image is not None
    assert report.existing_image.image_id == candidate.result.image_id
    assert report.adopt_command is None


def test_trial_recipes_rejects_a_non_regular_installed_descriptor_without_waiting(
    candidate: InstalledCandidate,
) -> None:
    app = candidate.prefix / "app"
    recipe = discover_recipes(app / "recipes", name=RECIPES[0], local=False)[RECIPES[0]]
    descriptor = recipe.runtime_directory / "runtime.json"
    descriptor.unlink()
    os.mkfifo(descriptor)

    scope = jobs.BuildScope(candidate.source, candidate.prefix)
    with pytest.raises(ValueError, match="not a regular file"):
        trial_recipes(app, scope, candidate.result.identifier)
    status = handoff(candidate)

    assert "not a regular file" in status.status
    assert status.verify_command is status.adopt_command is None


def test_inspect_trial_handoff_previews_attach_without_writes_when_unattached(
    candidate: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    root = candidate.source.parent
    before = snapshot(root)

    status = handoff(candidate)

    assert "not attached" in status.status.lower()
    assert status.verify_command == command(candidate, "attach")
    assert status.adopt_command is None
    assert any(".gguf" in line and "Missing" in line for line in status.prerequisites)
    assert any("CPU projector" in line for line in status.prerequisites)
    assert any(
        "Missing local MTP" in line and ".cache/strata/mtp" in line for line in status.prerequisites
    )
    assert status.prepare_command == (
        str(candidate.prefix / "bin/llm-recipes"),
        "prepare",
        RECIPES[0],
        "--models",
        str(candidate.models),
        "--dry-run",
    )
    assert snapshot(root) == before


def test_inspect_trial_handoff_accepts_local_cpu_projector_source_before_conversion(
    candidate: InstalledCandidate,
) -> None:
    recipe = discover_recipes(candidate.prefix / "app/recipes", local=False)[RECIPES[0]]
    lock = read_json(recipe.directory / "config/models.lock.json")
    projector = lock["projector"]
    root = candidate.models / recipe.data_subpath
    for path, spec in strata_weight_sources(root, lock, projector, use_vision=True):
        if spec["path"] == projector["source"]:
            path.parent.mkdir(parents=True)
            with path.open("wb") as source:
                source.truncate(spec["size_bytes"])
            break
    else:
        pytest.fail("Fixture must use a locked CPU vision projector")

    status = handoff(candidate)

    assert all("projector" not in line.casefold() for line in status.prerequisites)


def test_inspect_trial_handoff_blocks_invalid_scope_when_recipe_is_not_canonical(
    candidate: InstalledCandidate,
) -> None:
    status = handoff(candidate, "comfyui")

    assert "canonical recipe" in status.status
    assert status.verify_command is status.adopt_command is status.prepare_command is None


def test_inspect_trial_handoff_offers_resume_then_adoption_when_staging_recovers(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = interrupt_attach(candidate, monkeypatch, after_writes=0)
    root = candidate.source.parent
    before = snapshot(root)

    partial = handoff(candidate)

    assert "incomplete" in partial.status.lower()
    assert partial.verify_command == command(candidate, "resume")
    assert partial.adopt_command is None
    assert snapshot(root) == before

    monkeypatch.setattr(upgrade_runtime, "prepare_models", prepare_strata_fixture)
    monkeypatch.setattr(model_smoke, "fingerprint", STRATA_FINGERPRINT)
    assert launch.main(candidate.command(RECIPES[0], "resume")) == 0
    assert candidate.states()[RECIPES[0]]["candidate"] == state["candidate"]
    assert handoff(candidate).adopt_command == command(candidate, "adopt")


def test_inspect_trial_handoff_does_not_offer_resume_when_staging_is_unreadable(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = interrupt_attach(candidate, monkeypatch, after_writes=0)
    files = state["files"]
    assert isinstance(files, dict)
    checkout = Path(str(state["candidate"]))
    (blocked,) = (checkout / name for name in files if name.endswith("/versions.lock.json"))
    original_stat, original_lstat = Path.stat, Path.lstat

    def stat_path(path: Path, *, follow_symlinks: bool = True) -> os.stat_result:
        if blocked == path:
            raise PermissionError(f"Cannot inspect candidate file: {path}")
        return original_stat(path, follow_symlinks=follow_symlinks)

    def lstat_path(path: Path) -> os.stat_result:
        if blocked == path:
            raise PermissionError(f"Cannot inspect candidate file: {path}")
        return original_lstat(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "stat", stat_path)
        patch.setattr(Path, "lstat", lstat_path)
        status = handoff(candidate)

    assert "Cannot inspect candidate file" in status.status
    assert status.verify_command is status.adopt_command is None


def test_inspect_trial_handoff_offers_resume_without_adopt_when_smoke_failed(
    candidate: InstalledCandidate,
) -> None:
    assert launch.main(candidate.command(RECIPES[1], "attach")) == 1

    status = handoff(candidate, RECIPES[1])

    assert "not verified" in status.status.lower()
    assert status.verify_command == command(candidate, "resume", RECIPES[1])
    assert status.adopt_command is None


def test_inspect_trial_handoff_rejects_another_root_when_attachment_exists(
    candidate: InstalledCandidate,
) -> None:
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    other = candidate.models.parent / "unrelated data"
    other.mkdir()

    status = handoff(candidate, models=other)

    assert "data root differs" in status.status
    assert status.verify_command is status.adopt_command is status.prepare_command is None


def test_inspect_trial_handoff_does_not_offer_adopt_when_saved_fingerprint_is_stale(
    verified_strata: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(model_smoke, "fingerprint", lambda *_: "9" * 64)

    status = handoff(verified_strata)

    assert "stale" in status.status.lower()
    assert status.verify_command == command(verified_strata, "resume")
    assert status.adopt_command is None


def sparse_file(path: Path, size: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as stream:
        stream.truncate(size)


def artifact_inventory(folder: Path, names: list[str]) -> dict[str, dict[str, int | str]]:
    return {
        name: {"size": info.st_size, "mtime_ns": info.st_mtime_ns, "sha256": "0" * 64}
        for name in names
        if (info := (folder / name).stat())
    }


def prepare_strata_fixture(recipe: Recipe, models: Path, *_: object, **__: object) -> None:
    root = models / recipe.data_subpath
    lock = read_json(recipe.directory / "config/models.lock.json")
    projector = lock.get("projector")
    if projector and recipe.vision == "cpu":
        sparse_file(root / "prepared" / projector["path"], projector["size_bytes"])
    for path, spec in strata_weight_sources(
        root, lock, projector, use_vision=recipe.vision == "cpu"
    ):
        sparse_file(path, spec["size_bytes"])
    prepared = root / "prepared" / recipe.runtime_directory.name
    for name in STRATA_PACK_FILES:
        sparse_file(prepared / strata_pack_path(lock) / name, 1)
    for name in STRATA_DRAFT_FILES:
        sparse_file(prepared / "mtp/rt" / name, Q2_EXPERT_BYTES if name == "experts.bin" else 2)
    (prepared / "mtp/rt/dense.txt").write_text("tensor bf16 1 1 0 2\n")
    versions = read_json(recipe.runtime_directory / "container/versions.lock.json")
    (prepared / "prepared.json").write_text(
        json.dumps(
            {
                "models": {key: value for key, value in lock.items() if key != "projector"},
                "image": versions,
                "artifact_schema": 1,
            }
        )
    )

    pack = prepared / strata_pack_path(lock)
    shards = source_bundle(models, lock["model_id"])
    shard_names = [
        item["path"]
        for item in lock["files"]
        if not projector or item["path"] != projector["source"]
    ]
    inventory = {
        "schema": 1,
        "shards": artifact_inventory(shards, shard_names),
        "projector": (
            artifact_inventory(root / "prepared", [projector["path"]]) if projector else {}
        ),
        "pack": {"files": artifact_inventory(pack, list(STRATA_PACK_FILES))},
        "mtp": {"files": artifact_inventory(prepared / "mtp/rt", list(STRATA_DRAFT_FILES))},
    }
    (prepared / "artifacts.json").write_text(json.dumps(inventory))


@pytest.fixture
def verified_strata(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> InstalledCandidate:
    monkeypatch.setattr(upgrade_runtime, "prepare_models", prepare_strata_fixture)
    monkeypatch.setattr(model_smoke, "fingerprint", STRATA_FINGERPRINT)
    assert launch.main(candidate.command(RECIPES[0], "attach")) == 0
    return candidate


def test_inspect_trial_handoff_offers_explicit_adopt_when_evidence_is_current(
    verified_strata: InstalledCandidate, prohibit_trial_execution: None
) -> None:
    before = snapshot(verified_strata.source.parent)

    status = handoff(verified_strata)

    assert status.status == "Verified for this recipe and data root; not adopted."
    assert status.adopt_command == command(verified_strata, "adopt")
    assert status.verify_command is status.prepare_command is None
    assert snapshot(verified_strata.source.parent) == before


def test_inspect_trial_handoff_reports_stale_evidence_when_prepared_payload_disappears(
    verified_strata: InstalledCandidate,
) -> None:
    selected = Path(str(verified_strata.states()[RECIPES[0]]["candidate"]))
    recipe = discover_recipes(selected / "recipes", local=False)[RECIPES[0]]
    prepared = (
        verified_strata.models / recipe.data_subpath / "prepared" / recipe.runtime_directory.name
    )
    (prepared / "mtp/rt" / STRATA_DRAFT_FILES[0]).unlink()

    status = handoff(verified_strata)

    assert "stale" in status.status.lower()
    assert status.adopt_command is None


def _trial_prepared(candidate: InstalledCandidate) -> Path:
    checkout = Path(str(candidate.states()[RECIPES[0]]["candidate"]))
    recipe = discover_recipes(checkout / "recipes", local=False)[RECIPES[0]]
    return candidate.models / recipe.data_subpath / "prepared" / recipe.runtime_directory.name


@pytest.mark.parametrize("kind", ["symlink", "fifo"])
def test_inspect_trial_handoff_rejects_non_regular_receipts_without_reading_them(
    verified_strata: InstalledCandidate, kind: str
) -> None:
    receipt = _trial_prepared(verified_strata) / "prepared.json"
    original = receipt.rename(receipt.with_suffix(".original.json"))
    if kind == "fifo":
        os.mkfifo(receipt)
    else:
        receipt.symlink_to(original)

    status = handoff(verified_strata)

    assert "stale" in status.status.lower()
    assert status.adopt_command is None


@pytest.mark.parametrize("artifact", ["mtp", "projector", "shards"])
def test_inspect_trial_handoff_rejects_changed_prepared_file_with_the_same_size(
    verified_strata: InstalledCandidate, artifact: str
) -> None:
    prepared = _trial_prepared(verified_strata)
    inventory = read_json(prepared / "artifacts.json")
    if artifact == "mtp":
        payload = prepared / "mtp/rt" / STRATA_DRAFT_FILES[0]
    elif artifact == "projector":
        payload = prepared.parent / next(iter(inventory["projector"]))
    else:
        recipe = discover_recipes(verified_strata.prefix / "app/recipes", local=False)[RECIPES[0]]
        lock = read_json(recipe.directory / "config/models.lock.json")
        bundle = source_bundle(verified_strata.models, lock["model_id"])
        payload = bundle / next(iter(inventory["shards"]))
    original_mtime = payload.stat().st_mtime_ns
    with payload.open("r+b") as stream:
        stream.write(b"x")
    os.utime(payload, ns=(original_mtime, original_mtime + 1_000_000_000))

    status = handoff(verified_strata)

    assert "stale" in status.status.lower()
    assert status.adopt_command is None


def test_inspect_trial_handoff_leaves_verification_unconfirmed_without_strata_inventory(
    verified_strata: InstalledCandidate,
) -> None:
    receipt = _trial_prepared(verified_strata) / "prepared.json"
    legacy = read_json(receipt)
    del legacy["artifact_schema"]
    receipt.write_text(json.dumps(legacy))

    status = handoff(verified_strata)

    assert "unconfirmed" in status.status.lower()
    assert status.adopt_command is None


def test_inspect_trial_handoff_offers_no_commands_while_family_trial_is_busy(
    verified_strata: InstalledCandidate,
) -> None:
    lock = verified_strata.source / ".git/strata-upgrade.lock"
    with file_guard(lock, exclusive=True):
        status = handoff(verified_strata)

    assert "busy" in status.status.lower()
    assert status.verify_command is status.adopt_command is status.prepare_command is None


def test_inspect_trial_handoff_reports_active_selection_after_cli_adopts(
    verified_strata: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(upgrade_strata, "_image_id", lambda *_: "sha256:" + "b" * 64)
    monkeypatch.setattr(upgrade_strata, "check_ready_recipe", Mock())
    assert launch.main(verified_strata.command(RECIPES[0], "adopt")) == 0
    before = snapshot(verified_strata.source.parent)

    status = handoff(verified_strata)

    assert status.status == "Adopted locally; recorded smoke evidence is current."
    assert status.verify_command is status.adopt_command is status.prepare_command is None
    other_recipe = handoff(verified_strata, RECIPES[1])
    assert other_recipe.verify_command == command(verified_strata, "attach", RECIPES[1])
    assert other_recipe.adopt_command is None
    assert snapshot(verified_strata.source.parent) == before


@pytest.mark.parametrize("candidate", ["comfyui"], indirect=True)
def test_inspect_trial_handoff_leaves_smoke_unconfirmed_when_checkpoint_would_need_hashing(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(candidate.prefix / "app/recipes", local=False)["comfyui"]
    checkpoint = load_checkpoint(recipe)
    sparse_file(checkpoint.path(candidate.models), checkpoint.size_bytes)
    assert launch.main(candidate.command("comfyui", "attach", candidate=COMFY_RELEASE)) == 0
    monkeypatch.setattr(comfyui_smoke, "fingerprint", COMFYUI_FINGERPRINT)
    monkeypatch.setattr(
        comfyui_smoke,
        "checked_checkpoint",
        Mock(side_effect=AssertionError("must not hash weights")),
    )
    before = snapshot(candidate.source.parent)

    status = handoff(candidate, "comfyui")

    assert "unconfirmed" in status.status.lower()
    assert status.adopt_command is None
    assert snapshot(candidate.source.parent) == before


@pytest.mark.parametrize("candidate", ["comfyui"], indirect=True)
def test_inspect_trial_handoff_checks_comfyui_receipt_when_cached_checkpoint_is_current(
    candidate: InstalledCandidate, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = discover_recipes(candidate.prefix / "app/recipes", local=False)["comfyui"]
    checkpoint = load_checkpoint(recipe)
    sparse_file(checkpoint.path(candidate.models), checkpoint.size_bytes)
    monkeypatch.setenv("LLM_RECIPES_RUNTIME", str(candidate.prefix))
    with monkeypatch.context() as patch:
        # Substitute model bytes only; preparation writes the real scoped identity record.
        patch.setattr(
            prepare_comfyui_models, "_checkpoint_digest", Mock(return_value=checkpoint.sha256)
        )
        prepare_comfyui_models.prepare_checkpoint(
            checkpoint, candidate.models, allow_download=False
        )
    monkeypatch.setattr(comfyui_smoke, "fingerprint", COMFYUI_FINGERPRINT)
    monkeypatch.setattr(
        prepare_comfyui_models,
        "_checkpoint_digest",
        Mock(side_effect=AssertionError("must not hash weights")),
    )
    assert launch.main(candidate.command("comfyui", "attach", candidate=COMFY_RELEASE)) == 0

    status = handoff(candidate, "comfyui")

    assert status.adopt_command == (
        str(candidate.prefix / "bin/llm-recipes"),
        *candidate.command("comfyui", "adopt", candidate=COMFY_RELEASE),
    )
    (receipt,) = candidate.models.glob("comfyui-trials/*/comfyui/*/acceptance.json")
    receipt.write_text("{}")
    assert (stale := handoff(candidate, "comfyui")).adopt_command is None
    assert "modified acceptance receipt" in stale.status


def test_inspect_trial_handoff_reports_local_mtp_when_tensor_cache_is_valid(
    candidate: InstalledCandidate,
) -> None:
    recipe = discover_recipes(candidate.prefix / "app/recipes", local=False)[RECIPES[1]]
    mtp = read_json(recipe.directory / "config/models.lock.json")["mtp"]
    write_source(
        strata_mtp_cache(candidate.models, mtp["repository"], mtp["revision"]),
        repository=mtp["repository"],
        revision=mtp["revision"],
    )

    status = handoff(candidate, RECIPES[1])

    assert status.verify_command == command(candidate, "attach", RECIPES[1])
    assert not any("MTP" in line for line in status.prerequisites)


def test_observe_trial_prerequisites_blocks_missing_exl3_draft_when_target_is_present(
    tmp_path: Path,
) -> None:
    from exl3_artifacts import locked_files, source_path
    from runtime_trial_status import observe_trial_prerequisites

    recipe_id = "tabbyapi-qwen3.8-27b-exl3"
    recipe = discover_recipes(Path("recipes").resolve(), local=False, name=recipe_id)[recipe_id]
    lock = read_json(recipe.directory / "config/models.lock.json")
    for name, spec in locked_files(lock["target"]).items():
        path = source_path(tmp_path, lock["target"]) / name
        path.parent.mkdir(parents=True, exist_ok=True)
        sparse_file(path, spec["size_bytes"])

    observations = observe_trial_prerequisites(recipe, tmp_path)

    assert any(
        item.blocks_verification
        and item.path is not None
        and item.path.is_relative_to(source_path(tmp_path, lock["draft"]))
        for item in observations
    )


@pytest.mark.parametrize("donor_state", ["intact", "damaged", "candidate-output"])
def test_observe_trial_prerequisites_offers_pinned_mtp_fetch_only_for_intact_legacy_donor(
    tmp_path: Path, donor_state: str
) -> None:
    from candidate_model_inputs import StrataMtpDownload
    from runtime_trial_status import (
        StrataMtpPins,
        observe_trial_prerequisites,
        verify_candidate_mtp,
    )

    recipe = discover_recipes(Path("recipes").resolve(), local=False, name=RECIPES[0])[RECIPES[0]]
    lock = read_json(recipe.directory / "config/models.lock.json")
    versions = read_json(recipe.runtime_directory / "container/versions.lock.json")
    donor = tmp_path / recipe.data_subpath / "prepared" / recipe.runtime_directory.name
    draft = donor / "mtp/rt"
    for name in STRATA_DRAFT_FILES:
        sparse_file(draft / name, Q2_EXPERT_BYTES if name == "experts.bin" else 2)
    (draft / "dense.txt").write_text("tensor bf16 1 1 0 2\n")
    models = {key: value for key, value in lock.items() if key != "projector"}
    (donor / "prepared.json").write_text(json.dumps({"models": models, "image": versions}))
    versions["sources"]["strata"]["revision"] = "a" * 40
    if donor_state == "damaged":
        (draft / "dense.bin").unlink()
    release = donor.name if donor_state == "candidate-output" else "candidate"
    before = snapshot(tmp_path)

    observations = observe_trial_prerequisites(
        recipe,
        tmp_path,
        candidate_release=release,
        candidate_versions=versions,
        approve_downloads=True,
        candidate_repairs=True,
    )

    mtp = next(item for item in observations if "MTP" in item.summary)
    if donor_state == "intact":
        assert mtp.action == "fetch"
        assert isinstance(mtp.download, StrataMtpDownload)
        assert mtp.download.path == strata_mtp_cache(
            tmp_path, lock["mtp"]["repository"], lock["mtp"]["revision"]
        )
        pins = StrataMtpPins({"mtp.test": "b" * 64}, {})
        assert verify_candidate_mtp(recipe, tmp_path, release, versions, mtp, pins)
    else:
        assert mtp.blocks_verification
    assert snapshot(tmp_path) == before


def test_trial_conversion_descriptions_lists_conditional_strata_pack_and_enabled_draft() -> None:
    from runtime_trial_status import trial_conversion_descriptions

    pack, draft = trial_conversion_descriptions("strata", "on", ())

    assert "Strata pack" in pack
    assert "if" in pack
    assert "MTP draft" in draft
    assert "if" in draft
    assert trial_conversion_descriptions("strata", "off", ()) == (pack,)


def test_trial_conversion_descriptions_lists_exl3_draft_only_when_conversion_is_needed(
    tmp_path: Path,
) -> None:
    from exl3_artifacts import conversion_path, prepared_root
    from exl3_fixtures import write_conversion
    from runtime_trial_status import observe_trial_prerequisites, trial_conversion_descriptions

    recipe_id = "tabbyapi-qwen3.8-27b-exl3"
    recipe = discover_recipes(Path("recipes").resolve(), local=False, name=recipe_id)[recipe_id]
    lock = read_json(recipe.directory / "config/models.lock.json")
    family = recipe.runtime_source.name
    missing = observe_trial_prerequisites(
        recipe, tmp_path, approve_downloads=True, candidate_repairs=True
    )
    donor = prepared_root(tmp_path / recipe.data_subpath, recipe.runtime_directory.name)
    write_conversion(conversion_path(donor, lock), lock, {"runtime": "fixture"})
    reusable = observe_trial_prerequisites(
        recipe, tmp_path, approve_downloads=True, candidate_repairs=True
    )

    (conversion,) = trial_conversion_descriptions(family, "on", missing)

    assert "Convert" in conversion
    assert "EXL3 draft" in conversion
    assert not trial_conversion_descriptions(family, "off", missing)
    assert not trial_conversion_descriptions(family, "on", reusable)

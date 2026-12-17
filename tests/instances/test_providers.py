"""Exercise the same admission, journal and Docker wire boundary across runtime families."""

import io
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from hashlib import sha256
from pathlib import Path

import pytest

from llm_recipes.adapters import radiance, strata, tabbyapi
from llm_recipes.adapters.radiance import adapter as rad
from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request, Workspace
from llm_recipes.application.models.importing import import_request
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.application.profiles import Draft, Profile
from llm_recipes.application.profiles.portable import export_profile, import_profile
from llm_recipes.application.verification import Verifier
from llm_recipes.bootstrap import Launcher, launcher
from llm_recipes.domain.contracts import Problem, Reason, canonical
from llm_recipes.infrastructure.downloads import Response
from tests.adapters.radiance.fixture import create_model
from tests.adapters.strata.fixture import gguf
from tests.adapters.tabbyapi.fixture import write_model
from tests.instances.external import DEVICE, External, Hardware, Process
from tests.instances.test_lifecycle import ready, start
from tests.instances.test_runtime import approve, preview


@pytest.fixture(params=["strata", "radiance", "tabbyapi"])
def family(request: pytest.FixtureRequest) -> str:
    return str(request.param)


def release(app: Launcher, family: str, path: Path) -> str:
    path.mkdir()
    provider = {"strata": strata, "radiance": radiance, "tabbyapi": tabbyapi}[family]
    bundle = provider.stage(
        Path(__file__).resolve().parents[2] / "src/llm_recipes/runtime_contexts" / family, path
    )
    request = Request("runtimes.install", str(path), (("digest", bundle.sha256),))
    with pytest.raises(Problem):
        preview(app, replace(request, options=(("digest", "0" * 64),)))
    result = app.run_worker(approve(app, preview(app, request), "release"), 1)
    assert result.state == JobState.SUCCEEDED
    path.rename(path.with_name("unavailable"))
    return str(dict(result.progress[0].outputs)["release"])


def configured(
    path: Path, family: str, run: External, patch: pytest.MonkeyPatch, *, compatible: bool = True
) -> tuple[Launcher, Profile, Path]:
    app = launcher(None, False, authority=path / "authority", host=Hardware(path), run=run)
    store = app.store.initialize()
    runtime = release(app, family, path / "stage")
    source = path / "model.gguf"
    if compatible and family == "radiance":
        source = create_model(path / "other-name.rad")
        patch.setattr(
            rad, "MODEL_PIN", (source.stat().st_size, sha256(source.read_bytes()).hexdigest())
        )
    elif compatible and family == "tabbyapi":
        source = write_model(path / "main")
    elif compatible:
        source.write_bytes(gguf())
    else:
        source = create_model(path / "unknown.rad")
    request = (
        import_request((source,), "symlink")
        if source.suffix == ".gguf"
        else Request("models.add", str(source))
    )
    key = approve(app, preview(app, request), "register")
    assert app.run_worker(key, 1).state == JobState.SUCCEEDED
    (variant,) = app.materials(store).models.catalog.list(Kind.VARIANT)
    draft = Draft("API", variant.id, runtime, DEVICE.claim, 5190, "local-api", (("context", 4096),))
    if source.is_dir():
        source = source / "model.safetensors"
    return replace(app, verifier=Verifier(ready)), app.profiles().create(draft), source


def test_build_needs_no_model_or_gpu_for_registered_provider(tmp_path: Path, family: str) -> None:
    run = External(base=True)
    app = launcher(None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run)
    app.store.initialize()
    runtime = release(app, family, tmp_path / "stage")

    review = preview(app, Request("runtimes.build", runtime))

    assert [s.kind for s in review.steps] == ["build-image"]
    assert "gpu" not in review.steps[0].access
    assert ("network" in review.steps[0].access) == (family != "radiance")
    assert app.run_worker(approve(app, review, "build"), 1).state == JobState.SUCCEEDED
    assert run.effects == ["build"]


def test_start_uses_exact_read_only_view_and_observed_api_across_runtimes(
    tmp_path: Path, family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, source = configured(tmp_path, family, run, monkeypatch)
    plan = preview(app, Request("prepare", profile.id))
    assert not plan.blockers
    assert profile.draft.model in str(dict(plan.facts)["resources"])
    assert app.run_worker(approve(app, plan, "prepare"), 1).state == JobState.SUCCEEDED

    instance = start(app, profile)

    process = run.processes[instance.container]
    port = 8090 if family == "radiance" else 8000
    assert process.value("--publish") == f"127.0.0.1:5190:{port}/tcp"
    assert process.mounts["/model/" + source.name] == source
    assert process.args[-1] == "local-api"
    service = app.instances().describe_connection(instance)
    assert service.context == 4096
    assert service.served_id == "local-api"
    assert dict(service.capabilities)["images"] == "disabled"
    wrong = replace(app, verifier=Verifier(lambda *_: b'{"data":[{"id":"wrong"}]}'))
    with pytest.raises(Problem) as refused:
        wrong.instances().describe_connection(instance)
    assert refused.value.reason == Reason.CHANGED
    (row,) = app.observe(Workspace.INSTANCES).rows
    stop = Request("instances.stop", instance.key, (("revision", row.revision),))
    assert app.run_worker(approve(app, preview(app, stop), "stop"), 1).state == JobState.SUCCEEDED
    assert process.status == "exited"


def test_prepare_blocks_incompatible_artifacts_without_dispatch(
    tmp_path: Path, family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, _ = configured(tmp_path, family, run, monkeypatch, compatible=False)

    review = preview(app, Request("prepare", profile.id))

    assert review.blockers
    assert not run.effects


def test_prepare_rejects_missing_approved_source_before_build(
    tmp_path: Path, family: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, source = configured(tmp_path, family, run, monkeypatch)
    job = approve(app, preview(app, Request("prepare", profile.id)), "prepare")
    source.unlink()

    with pytest.raises(Problem) as refusal:
        app.run_worker(job, 1)

    expected = Reason.CHANGED if family == "tabbyapi" else Reason.MISSING
    assert refusal.value.reason == expected
    assert app.jobs.inspect_job(job).state == JobState.QUEUED
    assert not run.effects


def test_start_shares_read_only_tokenizer_blobs_across_managed_model_and_draft(
    tmp_path: Path,
) -> None:
    run = External()
    payloads: dict[str, bytes] = {}

    @contextmanager
    def fetch(pin: PinnedFile, offset: int) -> Iterator[Response]:
        assert not offset
        yield Response(200, "", pin.size, io.BytesIO(payloads[pin.url]))

    app = launcher(
        None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run, fetch=fetch
    )
    app = replace(app, verifier=Verifier(ready))
    store = app.store.initialize()
    runtime = release(app, "tabbyapi", tmp_path / "stage")
    catalog = app.materials(store).models.catalog

    def acquire(role: str, *, split: bool) -> str:
        source = write_model(tmp_path / role, split=split)
        files = []
        for path in sorted(source.iterdir()):
            url = f"https://example.invalid/{role}/{path.name}"
            payloads[url] = body = path.read_bytes()
            files.append(
                {
                    "name": path.name,
                    "url": url,
                    "size": len(body),
                    "sha256": sha256(body).hexdigest(),
                }
            )
        manifest = tmp_path / f"{role}.json"
        manifest.write_text(canonical({"schema": 1, "files": files}))
        request = Request("models.acquire", str(manifest))
        result = app.run_worker(approve(app, preview(app, request), role), 1)
        assert result.state == JobState.SUCCEEDED, result.progress
        model = catalog.get(str(dict(result.progress[-1].outputs)["model"]))
        return dict(model.inputs)["variant"]

    model = acquire("primary", split=False)
    draft = acquire("draft", split=True)
    profile = app.profiles().create(
        Draft(
            "API",
            model,
            runtime,
            DEVICE.claim,
            5190,
            "local-api",
            (("draft", True),),
            (("draft", draft),),
        )
    )
    review = preview(app, Request("prepare", profile.id))
    assert app.run_worker(approve(app, review, "prepare"), 1).state == JobState.SUCCEEDED

    instance = start(app, profile)

    process = run.processes[instance.container]
    for name in ("config.json", "tokenizer.json", "tokenizer_config.json"):
        shared = process.mounts["/model/" + name]
        assert shared == process.mounts["/draft/" + name]
        assert shared.is_relative_to(app.store.roots.data)
        for target in ("/model/", "/draft/"):
            assert (
                f"type=bind,src={shared},dst={target}{name},readonly,bind-recursive=disabled"
                in process.args
            )


@pytest.mark.parametrize("mode", ["native", "convert", "recover", "bad-output"])
def test_prepare_limits_gpu_use_to_reviewed_draft_and_binds_output(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    run = External(lost="wait" if mode == "recover" else "")
    app, profile, _ = configured(tmp_path, "tabbyapi", run, monkeypatch)
    source = write_model(tmp_path / "draft", native=mode == "native", split=True)
    job = approve(app, preview(app, Request("models.add", str(source))), "draft")
    assert app.run_worker(job, 1).state == JobState.SUCCEEDED
    models = app.materials(app.store.identity()).models.catalog.list(Kind.VARIANT)
    (draft,) = (m for m in models if m.id != profile.draft.model)
    settings = (("draft", True), ("draft_bits", 5))
    profile = app.profiles().edit(
        profile.id, 1, replace(profile.draft, assets=(("draft", draft.id),), settings=settings)
    )
    portable = export_profile(app.profiles(), profile.id)
    imported = import_profile(app.profiles(), portable.replace(b'"API"', b'"Copy"'))
    assert not imported.blockers
    assert imported.draft is not None
    assert imported.draft.assets == profile.draft.assets
    request = Request("prepare", profile.id)
    review = preview(app, request)
    assert not review.blockers
    assert (DEVICE.claim in review.claims) == (mode != "native")

    def convert(proc: Process) -> None:
        assert "--network=none" in proc.args
        assert "--device" in proc.args
        assert proc.args[-3:] == ("tabbyapi", "draft", "5")
        write_model(
            proc.mounts["/output"] / "draft", split=True, bits=4 if mode == "bad-output" else 5
        )

    monkeypatch.setattr(Process, "convert", convert)
    key = approve(app, review, "prepare")
    result = app.run_worker(key, 1)

    if mode == "bad-output":
        assert result.state == JobState.FAILED
        assert not app.materials(app.store.identity()).models.catalog.list(Kind.CONVERSION)
        return
    if mode == "recover":
        assert result.state == JobState.UNCERTAIN
        result = app.operations().reconcile(key, result.revision)
    assert result.state == JobState.SUCCEEDED, result.progress
    assert run.effects.count("start") == int(mode != "native")
    assert not preview(app, request).steps
    instance = start(app, profile)
    mounts = run.processes[instance.container].mounts
    if mode == "native":
        assert mounts["/draft/config.json"] == source / "config.json"
    else:
        assert mounts["/draft"].is_relative_to(app.store.roots.data / "conversions")
        assert "/draft/config.json" not in mounts


def test_prepare_blocks_draft_when_selection_is_missing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = External()
    app, profile, _ = configured(tmp_path, "tabbyapi", run, monkeypatch)
    app.profiles().edit(profile.id, 1, replace(profile.draft, settings=(("draft", True),)))

    review = preview(app, Request("prepare", profile.id))

    assert review.blockers
    assert not run.effects

from pathlib import Path

import pytest

from llm_recipes.application.catalog import Kind
from llm_recipes.application.contracts import JobState, Request
from llm_recipes.application.profiles import Draft
from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem, Reason
from tests.adapters.strata.fixture import DENSE_PREFIX, TENSORS, Tensor, gguf
from tests.instances.external import DEVICE, External, Hardware
from tests.instances.test_runtime import install, preview
from tests.models.legacy import admit_legacy_job


def _assert_prepare_blocked(tmp_path: Path, source: bytes) -> None:
    run = External()
    app = launcher(None, False, authority=tmp_path / "authority", host=Hardware(tmp_path), run=run)
    store = app.store.initialize()
    path = tmp_path / "model.gguf"
    path.write_bytes(source)
    key = admit_legacy_job(app, Request("models.add", str(path)), "register")
    assert app.run_worker(key, 1).state == JobState.SUCCEEDED
    catalog = app.materials(store).models.catalog
    (variant,) = catalog.list(Kind.VARIANT)
    release = install(app, tmp_path / "source")
    draft = Draft("Local", variant.id, release, DEVICE.claim, 5190, "local-api")
    profile = app.profiles().create(draft)
    dispatched: list[str] = []
    operations = app.operations(spawn=lambda job, _: dispatched.append(job))

    plan = preview(app, Request("prepare", profile.id))

    assert any("tensors:" in blocker for blocker in plan.blockers), plan.blockers
    with pytest.raises(Problem) as error:
        operations.approve(plan, "prepare")
    assert error.value.reason == Reason.BLOCKED
    assert not dispatched
    assert not run.effects
    assert not catalog.list(Kind.CONVERSION)


@pytest.mark.parametrize(
    "shapes",
    [
        pytest.param({"gate_exps": (4, 4)}, id="rank-two"),
        pytest.param({"down_exps": (2, 4, 2, 1)}, id="rank-four"),
        pytest.param({"gate_exps": (4, 4, 1)}, id="gate-expert-axis"),
        pytest.param(
            {"gate_exps": (4, 4, 1), "up_exps": (4, 4, 1), "down_exps": (4, 4, 1)},
            id="wrong-expert-count",
        ),
        pytest.param({"up_exps": (2, 4, 2)}, id="gate-up-mismatch"),
        pytest.param({"down_exps": (4, 2, 2)}, id="down-not-transposed"),
        pytest.param(
            {"gate_exps": (2, 4, 2), "up_exps": (2, 4, 2), "down_exps": (4, 2, 2)},
            id="router-width",
        ),
    ],
)
def test_prepare_blocks_equal_byte_experts_with_contradictory_axes(
    tmp_path: Path, shapes: dict[str, tuple[int, ...]]
) -> None:
    overrides = {f"blk.0.ffn_{role}.weight": shape for role, shape in shapes.items()}
    tensors = tuple((name, dtype, overrides.get(name, shape)) for name, dtype, shape in TENSORS)

    _assert_prepare_blocked(tmp_path, gguf(tensors=tensors))


@pytest.mark.parametrize(
    "prefix",
    [
        pytest.param((), id="missing-first-block"),
        pytest.param(DENSE_PREFIX[:2], id="partial-dense-ffn"),
        pytest.param(
            (*DENSE_PREFIX[:2], ("blk.0.ffn_down.weight", 0, (4, 2))), id="down-not-transposed"
        ),
        pytest.param(
            tuple((name, dtype, shape[::-1]) for name, dtype, shape in DENSE_PREFIX),
            id="incompatible-input-width",
        ),
    ],
)
def test_prepare_blocks_unverified_prefix_before_first_router(
    tmp_path: Path, prefix: tuple[Tensor, ...]
) -> None:
    remaining = tuple(tensor for tensor in TENSORS if not tensor[0].startswith("blk.0."))

    _assert_prepare_blocked(tmp_path, gguf(tensors=prefix + remaining))

import json
from dataclasses import replace

import pytest

from llm_recipes.adapters.radiance import SETTINGS, resolve, valid_command
from llm_recipes.application.contracts import Connection, InstanceKey
from llm_recipes.application.preparation.assessment import Inputs
from llm_recipes.application.verification import Verifier
from llm_recipes.domain.capacity import Fit
from llm_recipes.domain.compatibility import Outcome
from llm_recipes.domain.contracts import Options, Problem, Reason

from .test_start import INVALID_ARGUMENTS


def test_resolve_binds_reviewed_native_defaults_to_launch(inputs: Inputs) -> None:
    plan = resolve(inputs, host_bytes=64 << 30)

    (context,) = SETTINGS
    assert (context.key, context.unit, context.multiple_of) == ("context", "tokens", 256)
    assert (context.minimum, context.maximum) == (1024, 266240)
    assert plan.assessment.configuration.effective == (("context", 266240),)
    assert plan.assessment.compatibility.outcome == Outcome.COMPATIBLE
    assert plan.conversions == ()
    assert (plan.port, plan.model_id) == (8090, "local-model")
    assert plan.argv == (
        "/runtime/start",
        "--model",
        "/model",
        "radiance",
        "266240",
        "tiny.rad",
        "local-model",
    )
    assert valid_command(plan.argv)


def test_resolve_requires_exact_production_pin_regardless_of_name(unpinned: Inputs) -> None:
    (file,) = unpinned.variant.files
    renamed = replace(file, name="qwen4-35b-a3b-iq4r-v4-df2.rad")
    approved = replace(
        file,
        size=43512446976,
        sha256="22a77600f3848e6697bef8ca68754bc30a5f8e51a539c4a38ae07a61c35d2c43",
    )

    invalid = resolve(replace(unpinned, variant=replace(unpinned.variant, files=(renamed,))))
    pinned = resolve(replace(unpinned, variant=replace(unpinned.variant, files=(approved,))))

    assert invalid.assessment.compatibility.outcome == Outcome.UNSUPPORTED
    assert pinned.assessment.compatibility.outcome == Outcome.COMPATIBLE


def test_resolve_withholds_launch_and_estimates_for_unverified_variants(inputs: Inputs) -> None:
    model = inputs.variant
    (file,) = model.files
    for variant in (
        replace(model, format="gguf"),
        replace(model, architecture="other"),
        replace(model, quantization=("IQ4R",)),
        replace(model, metadata=(("vision", True),)),
        replace(model, tensors=("extra",)),
        replace(model, files=()),
        replace(model, files=(file, file)),
        replace(model, files=(replace(file, name="../tiny.rad"),)),
        replace(model, files=(replace(file, name="tiny.gguf"),)),
        replace(model, files=(replace(file, size=file.size + 1),)),
        replace(model, files=(replace(file, sha256="0" * 64),)),
    ):
        plan = resolve(replace(inputs, variant=variant), host_bytes=64 << 30)

        assert plan.assessment.compatibility.blockers
        assert plan.assessment.estimate.fit == Fit.UNKNOWN
        assert not plan.argv


def test_resolve_rejects_draft_and_unsupported_device_selections(inputs: Inputs) -> None:
    (gpu,) = inputs.devices
    other = replace(gpu, pci="0000:04:00.0")
    for plan in (
        resolve(inputs, draft=inputs.variant),
        resolve(replace(inputs, devices=(gpu, other))),
        resolve(replace(inputs, devices=(replace(gpu, gfx="gfx1100"),))),
        resolve(replace(inputs, devices=(replace(gpu, vram_bytes=0),))),
    ):
        assert plan.assessment.compatibility.blockers
        assert not plan.argv


@pytest.mark.parametrize(
    "options",
    [
        (("context", True),),
        (("context", 1025),),
        (("context", 768),),
        (("context", 266496),),
        (("context", 1024), ("context", 2048)),
        (("vision", True),),
        (("draft", True),),
        (("tp", 2),),
        (("kv-cache-dtype", "fp16"),),
        (("max-num-seqs", 2),),
        (("model", "https://invalid.example"),),
    ],
)
def test_resolve_refuses_unreviewed_settings(inputs: Inputs, options: Options) -> None:
    with pytest.raises(Problem) as error:
        resolve(inputs, options)

    assert error.value.reason == Reason.INVALID


@pytest.mark.parametrize("served_id", ["", "a.b", "A", "x\ny", "x'", "a" * 129])
def test_resolve_refuses_unsafe_model_id(inputs: Inputs, served_id: str) -> None:
    with pytest.raises(Problem) as error:
        resolve(inputs, served_id=served_id)

    assert error.value.reason == Reason.INVALID


def test_valid_command_rejects_helper_and_host_boundary_violations(inputs: Inputs) -> None:
    argv = resolve(inputs).argv
    assert not valid_command(())
    assert not valid_command(("/other", *argv[1:]))
    for args in INVALID_ARGUMENTS:
        assert not valid_command(("/runtime/start", *args))


def test_verify_reports_failed_inference_after_observing_expected_endpoint(inputs: Inputs) -> None:
    plan = resolve(inputs, (("context", 1024),), served_id="local-text", host_bytes=64 << 30)
    assert plan.argv[4:] == ("1024", "tiny.rad", "local-text")
    service = Connection(
        InstanceKey("unix:///run/docker.sock", "daemon", "a" * 64),
        "http://127.0.0.1:19283/v1",
        plan.model_id,
        1024,
        None,
        (),
    )

    def request(port: int, path: str, body: bytes) -> bytes:
        assert port == 19283
        if path == "/v1/models":
            return b'{"data":[{"id":"local-text"}]}'
        assert path == "/v1/chat/completions"
        assert json.loads(body)["model"] == "local-text"
        return b'{"model":"local-text","choices":[]}'

    verifier = Verifier(request)
    results = verifier.verify(service, (), lambda: None)

    assert results == (("model", "passed"), ("inference", "failed"))
    with pytest.raises(Problem) as mismatch:
        verifier.ready(replace(service, served_id="wrong-model"))
    assert mismatch.value.reason == Reason.CHANGED

"""Bind a projector source to the same blob publication journal as model acquisition."""

from dataclasses import asdict
from pathlib import Path

from llm_recipes.application.models import Variant
from llm_recipes.application.models.pins import projector_pin, projector_record
from llm_recipes.application.models.registration import Models
from llm_recipes.application.models.sources import PinnedFile
from llm_recipes.domain.contracts import Problem, Reason, Step, canonical, digest
from llm_recipes.domain.preparation import Need, Output, State, Work


def prerequisite(pin: PinnedFile, partial: int = 0) -> Need:
    step = Step(
        "download",
        pin.sha256,
        (("file", canonical(asdict(pin))), ("projector_pin", projector_record((pin,)).id)),
        size=pin.size,
        access=("network",),
        allow_reuse=True,
    )
    if partial:
        return Need(
            "projector",
            pin.sha256,
            State.INCOMPLETE,
            step,
            partial=partial,
            reason=f"Resume {pin.name} and verify the complete file",
        )
    return Need("projector", pin.sha256, State.MISSING, step, reason=f"Acquire {pin.name}")


def _source(models: Models, work: Work) -> PinnedFile:
    key = str(dict(work.step.inputs).get("projector_pin"))
    pin = projector_pin(models.catalog.get(key))
    if work.inputs or prerequisite(pin).producer != work.step:
        raise Problem(Reason.CHANGED, "Projector acquisition differs from approved source")
    return pin


def _variant(models: Models, pin: PinnedFile) -> Variant:
    scan = models.acquired(Path(pin.name), (pin,))
    if len(scan.variants) != 1 or scan.blockers:
        raise Problem(Reason.FAILED, "Expected one verified projector")
    return scan.variants[0]


def inspect(models: Models, work: Work) -> Output | None:
    pin = _source(models, work)
    if not models.available(pin):
        return None
    variant = _variant(models, pin)
    return Output(pin.sha256, digest(asdict(variant)), work.identity)


def acquire(models: Models, work: Work, intent: str, *, recover: bool = False) -> Output:
    _source(models, work)
    try:
        models.perform(work.step, intent, recover=recover)
    except Problem as error:
        if recover and error.reason == Reason.MISSING:
            raise Problem(Reason.FAILED, "Projector was not published") from error
        raise
    result = inspect(models, work)
    if result is None:
        raise Problem(Reason.UNCERTAIN, "Check projector publication")
    return result


def conversion_input(models: Models, source: Output, pin_id: str) -> Variant:
    pin = projector_pin(models.catalog.get(pin_id))
    step = prerequisite(pin).producer
    if not step or not models.available(pin):
        raise Problem(Reason.CHANGED, "Projector is unavailable")
    Work(step, ()).require(source)
    variant = _variant(models, pin)
    if digest(asdict(variant)) != source.proof:
        raise Problem(Reason.CHANGED, "Projector changed after acquisition")
    return variant

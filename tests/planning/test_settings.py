from dataclasses import replace

import pytest

from llm_recipes.application.contracts import Setting
from llm_recipes.domain.contracts import Options, Problem, Reason
from llm_recipes.domain.settings import resolve

CONTEXT = Setting("context", "Context", "int", 32, "Window", ("capacity",), "tokens", 1, 64)
DRAFT = Setting("draft", "Draft", "bool", False, "Draft model", ("prepare",))
CACHE = Setting(
    "cache",
    "Cache",
    "choice",
    "full",
    "Cache precision",
    ("capacity",),
    choices=("full", "half"),
    requires=(("draft", False),),
    advanced=True,
)


def test_resolve_returns_exact_release_defaults_and_overrides_in_key_order() -> None:
    release = (replace(CONTEXT, default=48), DRAFT, CACHE)

    effective = resolve(release, (("cache", "half"),))

    assert effective == (("cache", "half"), ("context", 48), ("draft", False))
    assert resolve(release, effective) == effective


@pytest.mark.parametrize(
    "overrides",
    [
        (("unknown", 1),),
        (("draft", 1),),
        (("context", True),),
        (("context", None),),
        (("context", 1.0),),
        (("context", 0),),
        (("context", 65),),
        (("cache", "other"),),
        (("context", 2), ("context", 3)),
    ],
)
def test_resolve_rejects_invalid_typed_overrides_on_load_and_execution(overrides: Options) -> None:
    with pytest.raises(Problem) as error:
        resolve((CONTEXT, DRAFT, CACHE), overrides)

    assert error.value.reason is Reason.INVALID


def test_resolve_rejects_conflicting_combination_without_substituting_defaults() -> None:
    with pytest.raises(Problem) as error:
        resolve((CACHE, DRAFT), (("draft", True), ("cache", "half")))

    assert error.value.resource == "cache"
    assert error.value.reason is Reason.CONFLICT
    assert resolve((CACHE, DRAFT), (("draft", True),)) == (("cache", "full"), ("draft", True))


@pytest.mark.parametrize(
    "descriptors",
    [
        (CONTEXT, CONTEXT),
        (replace(CONTEXT, default=65),),
        (replace(CONTEXT, kind="command"),),
        (replace(CONTEXT, minimum=70),),
        (replace(CONTEXT, multiple_of=0),),
        (replace(CONTEXT, multiple_of=-1),),
        (replace(CONTEXT, multiple_of=True),),
        (replace(CONTEXT, multiple_of=3),),
        (CONTEXT, replace(DRAFT, multiple_of=1)),
        (replace(CONTEXT, requires=(("draft", True),)),),
        (replace(CONTEXT, requires=(("draft", 1),)), DRAFT),
        (replace(CONTEXT, requires=(("context", 1),)),),
        (replace(CONTEXT, requires=(("draft", True),)), replace(DRAFT, requires=(("context", 1),))),
        (CONTEXT, replace(CACHE, choices=()), DRAFT),
        (CONTEXT, replace(CACHE, choices=("full", "full")), DRAFT),
        (CONTEXT, replace(CACHE, default="auto"), DRAFT),
        (CONTEXT, replace(DRAFT, choices=(False, 1))),
    ],
)
def test_resolve_rejects_invalid_release_even_with_valid_override(
    descriptors: tuple[Setting, ...],
) -> None:
    with pytest.raises(Problem) as error:
        resolve(descriptors, (("context", 1),))

    assert error.value.reason is Reason.INVALID


def test_resolve_rejects_non_finite_float_without_exposing_values() -> None:
    temperature = replace(CONTEXT, kind="float", default=1.0)

    with pytest.raises(Problem) as error:
        resolve((temperature,), (("context", float("nan")),))

    assert "nan" not in error.value.detail

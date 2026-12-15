from collections.abc import Callable
from dataclasses import replace

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.contracts import GPU, Setting
from llm_recipes.application.profiles import Draft, Profiles
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database.catalog import Catalog
from tests.database.test_catalog import catalog as catalog

GPU_A = GPU("host", "0000:01:00.0", "0x1234", 12, "gfx1100", 1024, "/dev/dri/renderD128", (10,))
SETTINGS = (
    Setting("context", "Context", "int", 4096, "Window", ("capacity",), "tokens", 1, 16384),
    Setting("vision", "Vision", "bool", False, "Images", ("prepare",)),
)


def seed(catalog: Catalog) -> None:
    catalog.publish(
        (
            Resource("weights", Kind.VARIANT, "model.gguf", "{}"),
            Resource("aux", Kind.VARIANT, "projector.gguf", "{}"),
            Resource("release", Kind.RELEASE, "Strata", "{}"),
            Resource("other", Kind.RELEASE, "Alternate", "{}"),
            Resource("image", Kind.INSTALLATION, "Image", "{}", (("release", "release"),)),
        )
    )


def test_create_persists_exact_references_and_effective_settings_across_restart(
    catalog: Catalog,
) -> None:

    seed(catalog)
    profiles = Profiles(catalog, lambda _: SETTINGS, lambda: (GPU_A,))
    draft = Draft(
        "Desk",
        "weights",
        "release",
        GPU_A.claim,
        5190,
        "served-id",
        settings=(("vision", True),),
        assets=(("projector", "aux"),),
        installation="image",
    )

    saved = profiles.create(draft)
    reopened = Profiles(Catalog(catalog.store, catalog.identity), lambda _: SETTINGS, lambda: ())

    assert reopened.get(saved.id) == saved
    assert saved.revision == 1
    assert saved.draft == draft
    assert dict(saved.effective) == {"context": 4096, "vision": True}
    assert saved.hardware == GPU_A
    assert dict(catalog.get(saved.id).inputs) == {
        "model": "weights",
        "projector": "aux",
        "release": "release",
        "installation": "image",
    }
    assert [ref.id for ref in catalog.consumers("aux")] == [saved.id]


@pytest.mark.parametrize("operation", ["edit", "remove", "duplicate"])
def test_change_refuses_stale_revision_and_keeps_newer_configuration(
    catalog: Catalog, operation: str
) -> None:

    seed(catalog)
    profiles = Profiles(catalog, lambda _: SETTINGS, lambda: (GPU_A,))
    draft = Draft("Desk", "weights", "release", GPU_A.claim, 5190, "served-id")
    old = profiles.create(draft)
    changed = profiles.edit(old.id, 1, replace(draft, port=5191, settings=(("context", 8192),)))

    actions: dict[str, Callable[[], object]] = {
        "edit": lambda: profiles.edit(old.id, 1, draft),
        "remove": lambda: profiles.remove(old.id, 1),
        "duplicate": lambda: profiles.duplicate(old.id, 1, "Copy"),
    }
    with pytest.raises(Problem) as caught:
        actions[operation]()

    assert caught.value.reason == Reason.CHANGED
    assert changed.revision == 2
    assert changed.draft.port == 5191
    assert profiles.get(old.id) == changed
    assert old.draft == draft
    assert len(catalog.list(Kind.PROFILE)) == 1


def test_remove_preserves_assets_and_duplicate_without_hardware(catalog: Catalog) -> None:

    seed(catalog)
    profiles = Profiles(catalog, lambda _: SETTINGS, lambda: (GPU_A,))
    draft = Draft("Desk", "weights", "release", GPU_A.claim, 5190, "served-id")
    original = profiles.create(draft)
    duplicate = profiles.duplicate(original.id, 1, "Copy")

    replace(profiles, devices=lambda: ()).remove(original.id, 1)

    assert duplicate.id != original.id
    assert duplicate.draft == replace(draft, name="Copy")
    assert catalog.get("weights").label == "model.gguf"
    assert catalog.get("release").label == "Strata"
    assert [ref.id for ref in catalog.consumers("weights")] == [duplicate.id]
    with pytest.raises(Problem) as caught:
        profiles.get(original.id)
    assert caught.value.reason == Reason.MISSING


@pytest.mark.parametrize(
    "change",
    ["name", "port", "bool", "device", "release", "variant", "wrong_install", "role", "api", "key"],
)
def test_create_refuses_invalid_or_unresolved_selection_without_saving(
    catalog: Catalog, change: str
) -> None:

    seed(catalog)
    profiles = Profiles(catalog, lambda _: SETTINGS, lambda: (GPU_A,))
    draft = Draft("Desk", "weights", "release", GPU_A.claim, 5190, "served-id")

    candidates = {
        "name": lambda: replace(draft, name=" "),
        "port": lambda: replace(draft, port=65536),
        "bool": lambda: replace(draft, port=True),
        "device": lambda: replace(draft, device="gpu:unknown"),
        "release": lambda: replace(draft, release="weights"),
        "variant": lambda: replace(draft, model="release"),
        "wrong_install": lambda: replace(draft, release="other", installation="image"),
        "role": lambda: replace(draft, assets=(("model", "aux"),)),
        "api": lambda: replace(draft, served_id="a\nb"),
        "key": lambda: replace(draft, settings=(("secret", "mock"),)),
    }
    with pytest.raises(Problem):
        profiles.create(candidates[change]())

    assert not catalog.list(Kind.PROFILE)


def test_edit_refuses_colliding_name_without_detaching_references(catalog: Catalog) -> None:

    seed(catalog)
    profiles = Profiles(catalog, lambda _: SETTINGS, lambda: (GPU_A,))
    draft = Draft("Desk", "weights", "release", GPU_A.claim, 5190, "served-id")
    first = profiles.create(draft)
    second = profiles.duplicate(first.id, 1, "Copy")

    with pytest.raises(Problem) as caught:
        profiles.edit(second.id, 1, replace(draft, name="DESK", model="aux"))

    assert caught.value.reason == Reason.CONFLICT
    assert profiles.get(second.id) == second
    assert not catalog.consumers("aux")

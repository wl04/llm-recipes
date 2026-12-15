from dataclasses import replace
from pathlib import Path
from uuid import uuid4

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.paths import Roots


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    store = Store(Roots.resolve(), tmp_path / "authority")
    return Catalog(store, store.initialize())


def test_publish_keeps_same_label_assets_and_ownership_distinct(catalog: Catalog) -> None:
    local = Resource(str(uuid4()), Kind.ARTIFACT, "weights", '{"path":"external"}')
    managed = replace(local, id=str(uuid4()), payload='{"path":"managed"}', ownership="receipt")
    variant = Resource(str(uuid4()), Kind.VARIANT, "q4", "{}", inputs=(("weights", local.id),))

    catalog.publish((variant, local, managed))

    reopened = Catalog(catalog.store, catalog.identity)
    assert set(reopened.list(Kind.ARTIFACT)) == {local, managed}
    assert reopened.get(variant.id) == variant
    assert reopened.consumers(local.id) == (variant,)
    assert reopened.consumers(managed.id) == ()


def test_publish_rolls_back_all_records_on_missing_reference(catalog: Catalog) -> None:
    release = Resource(str(uuid4()), Kind.RELEASE, "v1", "{}")
    instance = Resource(str(uuid4()), Kind.INSTANCE, "demo", "{}", inputs=(("image", "missing"),))

    with pytest.raises(Problem):
        catalog.publish((release, instance))

    assert not catalog.list(Kind.RELEASE)


def test_publish_refuses_stale_profile_and_preserves_launch_snapshot(catalog: Catalog) -> None:
    profile = Resource(str(uuid4()), Kind.PROFILE, "a", '{"port":9001}')
    launched = Resource(
        str(uuid4()), Kind.INSTANCE, "a", profile.payload, inputs=(("profile", profile.id),)
    )
    catalog.publish((profile, launched))
    newer = replace(profile, revision=2, label="renamed", payload='{"port":9002}')
    catalog.publish((newer,))

    with pytest.raises(Problem) as conflict:
        catalog.publish((replace(newer, label="stale"),))
    with pytest.raises(Problem):
        catalog.publish((replace(launched, revision=2, payload=newer.payload),))

    assert conflict.value.reason == Reason.CHANGED
    assert catalog.get(profile.id) == newer
    assert catalog.get(launched.id) == launched


def test_publish_refuses_changed_store_and_detects_altered_reference(catalog: Catalog) -> None:
    model = Resource(str(uuid4()), Kind.MODEL, "one", "{}")
    variant = Resource(str(uuid4()), Kind.VARIANT, "two", "{}", inputs=(("model", model.id),))
    with pytest.raises(Problem):
        Catalog(catalog.store, "wrong").publish((model,))
    catalog.publish((model, variant))
    with catalog.store.transaction() as db:
        db.execute("DELETE FROM edges")

    with pytest.raises(Problem) as changed:
        catalog.get(variant.id)
    assert changed.value.reason == Reason.CHANGED

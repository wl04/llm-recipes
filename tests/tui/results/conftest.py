from pathlib import Path

import pytest

from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.paths import Roots
from llm_recipes.infrastructure.reports import Reports


@pytest.fixture
def catalog(tmp_path: Path) -> Catalog:
    store = Store(Roots.resolve(), tmp_path / "authority")
    return Catalog(store, store.initialize())


@pytest.fixture
def reports(catalog: Catalog) -> Reports:
    return Reports(catalog.store.roots.data, catalog.identity, catalog)

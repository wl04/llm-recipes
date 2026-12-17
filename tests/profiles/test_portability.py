import json
from dataclasses import replace

import pytest

from llm_recipes.application.catalog import Kind, Resource
from llm_recipes.application.profiles import Draft, Profiles
from llm_recipes.application.profiles.portable import export_profile, import_profile
from llm_recipes.domain.contracts import Problem, canonical
from llm_recipes.infrastructure.database import Store
from llm_recipes.infrastructure.database.catalog import Catalog
from llm_recipes.infrastructure.paths import Roots
from tests.database.test_catalog import catalog as catalog
from tests.profiles.test_profiles import GPU_A, SETTINGS


def register(
    catalog: Catalog, prefix: str, *, bundle: str = "b" * 64, checksum: str = "a" * 64
) -> Profiles:
    catalog.publish(
        (
            Resource(
                prefix + "file",
                Kind.ARTIFACT,
                "model",
                canonical(
                    {
                        "path": "/private/location",
                        "sha256": checksum,
                        "size": 140,
                    }
                ),
                ownership="mock-receipt",
            ),
            Resource(prefix + "variant", Kind.VARIANT, "model", "{}", (("part", prefix + "file"),)),
            Resource(
                prefix + "release",
                Kind.RELEASE,
                "test",
                canonical(
                    {
                        "family": "strata",
                        "release": "v1",
                        "sha256": bundle,
                        "source": "/private/release",
                    }
                ),
            ),
            Resource(
                prefix + "install",
                Kind.INSTALLATION,
                "build",
                "{}",
                (("release", prefix + "release"),),
            ),
        )
    )
    return Profiles(catalog, lambda _: SETTINGS, lambda: (GPU_A,))


def exported(catalog: Catalog) -> bytes:

    profiles = register(catalog, "secret-")
    draft = Draft(
        "Example",
        "secret-variant",
        "secret-release",
        GPU_A.claim,
        5211,
        "example-api",
        settings=(("context", 8192),),
        installation="secret-install",
    )
    saved = profiles.create(draft)
    return export_profile(profiles, saved.id)


def test_export_preserves_strata_packing_selection(catalog: Catalog) -> None:
    profiles = register(catalog, "input-")
    compat = replace(SETTINGS[1], key="compat_bf16")
    profiles = replace(profiles, descriptors=lambda _: (*SETTINGS, compat))
    saved = profiles.create(
        Draft(
            "Example",
            "input-variant",
            "input-release",
            GPU_A.claim,
            5211,
            "api",
            settings=(("compat_bf16", True),),
        )
    )

    record = json.loads(export_profile(profiles, saved.id))

    assert record["settings"]["compat_bf16"] is True


def test_export_only_includes_content_and_release_requirements(catalog: Catalog) -> None:
    raw = exported(catalog)

    record = json.loads(raw)

    assert record["settings"] == {"context": 8192, "vision": False}
    assert record["assets"] == {"model": [{"sha256": "a" * 64, "size": 140}]}
    assert record["runtime"] == {"family": "strata", "release": "v1", "sha256": "b" * 64}
    for forbidden in (b"/private", b"secret-", b"mock-receipt", b"0000:", b"/dev/", b"install"):
        assert forbidden not in raw


def test_export_requires_a_content_pin_for_a_local_observation(catalog: Catalog) -> None:
    profiles = register(catalog, "local-", checksum="")
    saved = profiles.create(
        Draft(
            "Example",
            "local-variant",
            "local-release",
            GPU_A.claim,
            5211,
            "example-api",
            installation="local-install",
        )
    )

    with pytest.raises(Problem, match="checksum-pinned"):
        export_profile(profiles, saved.id)


def test_import_lists_missing_requirements_then_resolves_locally_without_saving(
    catalog: Catalog,
    tmp_path_factory: pytest.TempPathFactory,
) -> None:

    raw = exported(catalog)
    root = tmp_path_factory.mktemp("other")
    roots = Roots(root / "config", root / "state", root / "data", root / "cache")
    store = Store(roots, root / "authority")
    other = Catalog(store, store.initialize())
    empty = Profiles(other, lambda _: SETTINGS, lambda: ())

    missing = import_profile(empty, raw)
    installed = register(other, "local-")
    register(other, "hashless-", bundle="c" * 64, checksum="")
    resolved = import_profile(installed, raw)

    assert missing.draft is None
    assert set(missing.blockers) == {"Missing model", "Missing runtime", "No matching device"}
    assert resolved.blockers == ()
    assert resolved.draft == Draft(
        "Example",
        "local-variant",
        "local-release",
        GPU_A.claim,
        5211,
        "example-api",
        settings=(("context", 8192), ("vision", False)),
    )
    assert not other.list(Kind.PROFILE)
    assert not other.list(Kind.INSTANCE)


def test_import_reports_name_conflict_and_incompatible_hardware(catalog: Catalog) -> None:

    raw = exported(catalog)
    profiles = Profiles(catalog, lambda _: SETTINGS, lambda: (replace(GPU_A, gfx="gfx1200"),))

    result = import_profile(profiles, raw)

    assert set(result.blockers) == {"Profile name in use", "No matching device"}
    assert len(catalog.list(Kind.PROFILE)) == 1


@pytest.mark.parametrize("fault", ["schema", "hook", "path", "credential", "runtime", "bool"])
def test_import_rejects_nonportable_or_invalid_fields(catalog: Catalog, fault: str) -> None:

    record = json.loads(exported(catalog))
    match fault:
        case "schema":
            record["schema"] = True
        case "hook":
            record["command"] = "never-run"
        case "path":
            record["assets"]["model"][0]["path"] = "/private"
        case "credential":
            record["settings"]["api_key"] = "mock"
        case "runtime":
            record["runtime"]["sha256"] = "latest"
        case "bool":
            record["port"] = True
    profiles = Profiles(catalog, lambda _: SETTINGS, lambda: (GPU_A,))

    with pytest.raises(Problem):
        import_profile(profiles, canonical(record).encode())

    assert len(catalog.list(Kind.PROFILE)) == 1

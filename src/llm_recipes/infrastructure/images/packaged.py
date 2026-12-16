"""Verify and publish the release inputs shipped as installed package resources."""

from importlib.resources import files
from pathlib import Path
from tempfile import TemporaryDirectory

from llm_recipes.application.runtimes.bundles import Bundle
from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.images.bundles import LocalBundles, _directory, _Layout


def _source(family: str) -> Path:
    if family not in {"strata", "tabbyapi", "radiance"}:
        raise Problem(Reason.INVALID, "Unknown packaged runtime family")
    source = files("llm_recipes") / "runtime_contexts" / family
    if not isinstance(source, Path):
        raise Problem(Reason.UNSUPPORTED, "Expected unpacked runtime package resources")
    return source


class PackagedBundles:
    def __init__(self, local: LocalBundles) -> None:
        self._local = local

    def _read(self, family: str, expected: str, output: int | None = None) -> Bundle:
        bundle = self._local._read(
            _source(family),
            expected,
            _Layout.PACKAGED,
            output=(output, _Layout.STAGED) if output is not None else None,
        )
        if bundle.family != family:
            raise Problem(Reason.CHANGED, "Packaged bundle family mismatch", expected)
        return bundle

    def inspect(self, family: str, expected: str) -> Bundle:
        return self._read(family, expected)

    def publish(self, family: str, expected: str) -> tuple[Bundle, str | None]:
        with TemporaryDirectory(prefix="llm-recipes-bundle-") as directory:
            staging = Path(directory)
            with _directory(staging) as fd:
                self._read(family, expected, fd)
            return self._local.publish(staging, expected)

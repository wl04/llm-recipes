"""Resolve user paths without creating or registering a store."""

import os
import stat
import tomllib
from dataclasses import dataclass, replace
from pathlib import Path

from platformdirs import PlatformDirs

from llm_recipes.application.contracts import DataOrigin
from llm_recipes.domain.contracts import Problem, Reason


def configured_data(config: Path) -> Path | None:
    """Read only the saved value, independent of command and environment overrides."""
    try:
        fd = os.open(config / "settings.toml", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
        with os.fdopen(fd, "rb") as stream:
            if not stat.S_ISREG(os.fstat(fd).st_mode):
                raise Problem(Reason.INVALID, "Settings must be a regular file")
            raw = stream.read(65537)
        if len(raw) > 65536:
            raise Problem(Reason.INVALID, "Settings file too large")
        settings = tomllib.loads(raw.decode())
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot read settings") from exc
    except (ValueError, RecursionError) as exc:
        raise Problem(Reason.INVALID, "Cannot parse settings") from exc
    if not settings:
        return None
    if set(settings) != {"data"} or not isinstance(settings["data"], str):
        raise Problem(Reason.INVALID, "Invalid storage settings")
    return Path(settings["data"])


@dataclass(frozen=True, slots=True)
class Roots:
    config: Path
    state: Path
    data: Path
    cache: Path

    @classmethod
    def resolve(cls, data: Path | None = None) -> Roots:
        selection = cls.inspect(data)
        if selection.problem is not None:
            raise selection.problem
        return selection.roots

    @classmethod
    def inspect(cls, data: Path | None = None) -> RootSelection:
        paths = PlatformDirs("llm-recipes", ensure_exists=False)
        defaults = cls(
            paths.user_config_path,
            paths.user_state_path,
            paths.user_data_path,
            paths.user_cache_path,
        )
        try:
            configured = configured_data(defaults.config)
        except Problem as error:
            return RootSelection(defaults, DataOrigin.SETTINGS, error)
        override = os.environ.get(DataOrigin.ENVIRONMENT)
        if data is not None:
            selected, origin = data, DataOrigin.ARGUMENT
        elif override is not None:
            selected, origin = Path(override), DataOrigin.ENVIRONMENT
        elif configured is not None:
            selected, origin = configured, DataOrigin.SETTINGS
        else:
            selected, origin = defaults.data, DataOrigin.DEFAULT
        if not selected.is_absolute() or ".." in selected.parts or "\0" in str(selected):
            return RootSelection(
                defaults, origin, Problem(Reason.INVALID, "Use an absolute data directory")
            )
        return RootSelection(replace(defaults, data=selected), origin)


@dataclass(frozen=True, slots=True)
class RootSelection:
    """On failure, only the non-data roots are available for inspection."""

    roots: Roots
    origin: DataOrigin
    problem: Problem | None = None

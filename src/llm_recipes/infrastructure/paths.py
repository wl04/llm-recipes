"""Resolve user paths without creating or registering a store."""

import os
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

from platformdirs import PlatformDirs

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
        paths = PlatformDirs("llm-recipes", ensure_exists=False)
        config = paths.user_config_path
        configured = configured_data(config) or paths.user_data_path
        selected = data or Path(os.environ.get("LLM_RECIPES_DATA", configured))
        if not selected.is_absolute() or ".." in selected.parts:
            raise Problem(Reason.INVALID, "Use an absolute data directory")
        return cls(config, paths.user_state_path, selected, paths.user_cache_path)

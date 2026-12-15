"""Resolve user paths without creating or registering a store."""

import os
import stat
import tomllib
from dataclasses import dataclass
from pathlib import Path

from platformdirs import PlatformDirs

from llm_recipes.domain.contracts import Problem, Reason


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
        try:
            fd = os.open(config / "settings.toml", os.O_RDONLY | os.O_NONBLOCK | os.O_NOFOLLOW)
            try:
                if not stat.S_ISREG(os.fstat(fd).st_mode):
                    raise Problem(Reason.INVALID, "Settings must be a regular file")
                with os.fdopen(fd, "rb", closefd=False) as stream:
                    raw = stream.read(65537)
            finally:
                os.close(fd)
            if len(raw) > 65536:
                raise Problem(Reason.INVALID, "Settings file too large")
            settings = tomllib.loads(raw.decode())
        except FileNotFoundError:
            settings = {}
        except OSError as exc:
            raise Problem(Reason.UNAVAILABLE, "Cannot read settings") from exc
        except (ValueError, RecursionError) as exc:
            raise Problem(Reason.INVALID, "Cannot parse settings") from exc
        configured = settings.get("data", str(paths.user_data_path))
        if set(settings) - {"data"} or not isinstance(configured, str):
            raise Problem(Reason.INVALID, "Invalid storage settings")
        selected = data or Path(os.environ.get("LLM_RECIPES_DATA", configured))
        if not selected.is_absolute() or ".." in selected.parts:
            raise Problem(Reason.INVALID, "Use an absolute data directory")
        return cls(config, paths.user_state_path, selected, paths.user_cache_path)

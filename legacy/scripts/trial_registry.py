"""Locate the Git common directory that owns a checkout's retained trials."""

import subprocess
from pathlib import Path


def git_common_directory(root: Path) -> Path:
    """Accept a checkout, worktree, or Git common directory."""
    path = root.expanduser()
    command = ["git", "-C", str(path), "rev-parse", "--path-format=absolute", "--git-common-dir"]
    try:
        output = subprocess.run(command, capture_output=True, check=True, text=True).stdout
    except (OSError, subprocess.SubprocessError) as error:
        detail = (getattr(error, "stderr", None) or "").strip()
        guidance = (
            f"Cannot identify retained trial records for {path}; --trial-registry must name a "
            "checkout, worktree, or Git common directory"
        )
        raise ValueError(guidance + (f": {detail}" if detail else "")) from error
    return Path(output.strip()).resolve(strict=True)

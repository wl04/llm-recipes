"""Private installed process entry. Only the authority can supply the approved plan."""

import sys
from pathlib import Path

from llm_recipes.bootstrap import launcher
from llm_recipes.domain.contracts import Problem


def main(args: list[str], *, authority: Path | None = None) -> int:
    if len(args) != 4 or args[1] not in ("0", "1"):
        return 2
    expected, offline, key, revision = args
    try:
        app = launcher(None, offline == "1", authority=authority)
        if app.store.identity() != expected:
            return 3
        job = app.run_worker(key, int(revision))
    except ValueError:
        return 2
    except Problem:
        return 3
    return 0 if job.state == "succeeded" else 4


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))

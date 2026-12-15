"""Verify the complete converter inventory before the shared store seals its receipt."""

import stat
from pathlib import Path

from llm_recipes.domain.contracts import Problem, Reason
from llm_recipes.infrastructure.storage.discovery import inspect_local

from .commands import CONVERT, valid_command
from .conversion import Conversion
from .layout import layout


def verify_outputs(conversion: Conversion, root: Path) -> None:
    """Require exactly one native draft with the reviewed geometry, tokenizer and rate."""
    if (
        conversion.role != "draft"
        or conversion.outputs != ("draft",)
        or not valid_command(conversion.argv)
        or conversion.argv[:7] != CONVERT
        or conversion.settings != (("draft_bits", int(conversion.argv[-1])),)
    ):
        raise Problem(Reason.INVALID, "Expected the reviewed draft conversion")
    folder = root / "draft"
    try:
        if (
            root.resolve(strict=True) != root
            or list(root.iterdir()) != [folder]
            or not stat.S_ISDIR(folder.lstat().st_mode)
        ):
            raise Problem(Reason.INVALID, "Expected only a physical draft directory")
        names: set[str] = set()
        for item in folder.iterdir():
            info = item.lstat()
            if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1 or len(names) >= 4096:
                raise Problem(Reason.INVALID, "Unexpected or aliased draft output")
            names.add(item.name)
        scan = inspect_local(folder)
    except FileNotFoundError as exc:
        raise Problem(Reason.MISSING, "Missing draft output") from exc
    except OSError as exc:
        raise Problem(Reason.UNAVAILABLE, "Cannot inspect draft output") from exc
    if scan.blockers or len(scan.variants) != 1:
        raise Problem(Reason.INVALID, "Incomplete draft conversion")
    (model,) = scan.variants
    result = layout(model)
    if (
        result is None
        or names != {f.name for f in model.files}
        or result.geometry != conversion.geometry
        or result.bits != int(conversion.argv[-1])
    ):
        raise Problem(Reason.CHANGED, "Converted EXL3 draft differs from reviewed layout")

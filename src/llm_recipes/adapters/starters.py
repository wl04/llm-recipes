"""The launcher trusts these exact starter manifests, not moving upstream tags."""

from llm_recipes.application.runtimes.acquisition import Runtime
from llm_recipes.application.runtimes.starters import Starter

STARTERS = (
    Starter(
        Runtime(
            "87963e2ce7dcef504d2fdbeb59883fdb08877bb4a3a0e097e2a8b5fbd65b4fc7",
            "radiance",
            "v2.9.0",
            "linux/amd64",
            "gfx1201",
            ("rad", "qwen4-35b-a3b-iq4r-v4", "text-only", "no-draft"),
            "radiance-gfx1201-v1",
        ),
        "Wrap the pinned Radiance base image; no source compilation.",
    ),
    Starter(
        Runtime(
            "319a84e41f84adb9a32ab1320a1c5d6efcec9622b674ff6b87e6de802fb787a5",
            "strata",
            "v0.2.28",
            "linux/amd64",
            "gfx1201",
            ("gguf", "cpu-vision", "mtp"),
            "strata-hip-gfx1201-v1",
        ),
        "Compile pinned Strata source; build inputs require network access.",
    ),
    Starter(
        Runtime(
            "c2c67225eee563acf8fd9faa262cfe9f4342d6224f2f37ee203a95aa9a77798a",
            "tabbyapi",
            "v1.6.7",
            "linux/amd64",
            "gfx1201",
            ("exllamav3", "exl3", "draft"),
            "tabbyapi-exllamav3-gfx1201-v1",
        ),
        "Compile pinned ExLlamaV3 source for TabbyAPI; build inputs require network access.",
    ),
)

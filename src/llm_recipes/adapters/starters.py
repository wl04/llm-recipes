"""The launcher trusts these exact starter manifests, not moving upstream tags."""

from llm_recipes.application.runtimes.acquisition import Runtime
from llm_recipes.application.runtimes.starters import Starter

STARTERS = (
    Starter(
        Runtime(
            "071f9821485d201a7ec6fd553a846e8ee12322af3d3d198efcac2698963bfeff",
            "radiance",
            "v2.10.1",
            "linux/amd64",
            "gfx1201",
            ("rad", "qwen4-35b-a3b-iq4r-v4", "text-only", "no-draft"),
            "radiance-gfx1201-v1",
        ),
        "Wrap the pinned Radiance base image; no source compilation.",
    ),
    Starter(
        Runtime(
            "fe0fa22683379362fa8d8a8818e9b90199abeea336832ff6ff942b3270a84768",
            "strata",
            "v0.2.33",
            "linux/amd64",
            "gfx1201",
            ("gguf", "cpu-vision", "mtp"),
            "strata-hip-gfx1201-v1",
        ),
        "Compile pinned Strata source; build inputs require network access.",
    ),
    Starter(
        Runtime(
            "a1cfdf59e516fa8b4d9e1310e6988949853183f349f545c547517b857ea1a604",
            "tabbyapi",
            "v1.7.4",
            "linux/amd64",
            "gfx1201",
            ("exllamav3", "exl3", "draft"),
            "tabbyapi-exllamav3-gfx1201-v1",
        ),
        "Compile pinned ExLlamaV3 source for TabbyAPI; build inputs require network access.",
    ),
)

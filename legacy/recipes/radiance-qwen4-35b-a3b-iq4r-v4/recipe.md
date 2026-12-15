# Qwen4-35B-A3B IQ4R v4 · Radiance

This text-generation recipe pairs stock Radiance v2.9.0 with the publisher's native IQ4R v4 DF2 `.rad` model. The profile targets one AMD `gfx1201` device, one text sequence, i8 KV cache, and disk-backed n-gram placement. The file includes a drafter; the recipe does not enable it.

IQ4R is the quality-first choice among the two reviewed publisher quants. The publisher reports lower KL divergence and higher top-1 agreement than IQ3R, in exchange for higher memory use. These are not independent quality or peak VRAM measurements. See the [source and evidence review](../../docs/plans/radiance-rdna4-integration.md).

**Qualification pending.** The configured 266,240-token limit is a test ceiling, not evidence that 262,144 input tokens plus generation fit or work on an R9700. The recipe does not include a Pi preset or published performance results.

[Prepare and serve](setup.md) · [Shared runtime](../../docs/runtimes/radiance.md)

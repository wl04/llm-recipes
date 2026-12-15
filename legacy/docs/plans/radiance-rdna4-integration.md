# Radiance on RDNA4: Qwen4 integration plan

## First recipe

Add `radiance-qwen4-35b-a3b-iq4r-v4` for one Linux Radeon AI PRO R9700 (32 GiB, `gfx1201`), one text sequence, and a native Qwen4-35B-A3B IQ4R-V4 `.rad`. Use the embedded tokenizer, chat template, and native RoPE. The workstation acceptance target is **262,144 input tokens after chat formatting and at least 512 measured output tokens**. Configure `max-model-len: 266240` (4,096 nominal output headroom, not a tested output guarantee). The model's [native 1,048,576-position limit][qwen] is not a statement of hardware capacity.

| Input | Pin |
| --- | --- |
| Engine | Stock [StillDeadcode/Radiance v2.9.0][radiance], released 10 Dec 2026; [tag commit][tag] `acd90986892f8c6da16342989a24fc4850191d2a` |
| Container base | [Docker Hub linux/amd64 manifest][registry] `docker.io/stilldeadcode/radiance@sha256:e89e74c1905f7ec25c75a37af7921d4cc0859ee003ac391edb5cb974c5e6df13`; release metadata names `gfx1201` and the tagged source |
| Model | [StillDeadcode/qwen4-35b-a3b-iqr-v4][tree] at `d9d4be884da6da7b7b80cdc77fd3de6c38202bee`: `qwen4-35b-a3b-iq4r-v4-df2.rad`, 43,512,446,976 bytes, SHA-256 `22a77600f3848e6697bef8ca68754bc30a5f8e51a539c4a38ae07a61c35d2c43` |
| Fit fallback | Same model repository and revision: `qwen4-35b-a3b-iq3r-v4-df2.rad`, 40,746,958,848 bytes, SHA-256 `b41ff656ed96a4bd632fe0369cc406582acd265f52e8f3a04c270fd93d62daad`. Qualify it separately at the same context target; never substitute it silently. |

**Model choice.** The [publisher][card] reports 0.02164 mean KL and 95.12% top-1 agreement against BF16 for IQ4R, against 0.03417 and 93.91% for IQ3R. With the PLE table off-card, estimated footprints are 21.5 and 18.9 GiB respectively. These are not peak VRAM at 256K, and the quality measurements used BF16 KV, not int8 KV or an independent coding and tools benchmark. IQ4R is the first quality/fit candidate. IQ3R buys about 2.6 GiB of estimated capacity if the bottleneck is VRAM. IQ8R exceeds the one-card budget before long-context cache. Use the exact prequantized `.rad`; do not convert an Unsloth GGUF or download source BF16 in the preparation path.

## Evidence and known risks

- [Spizzerp's measured runs][benchmark] used a separate davetha IQ4R file, stock **2.5.0** versus six patches, four configured slots, and a 200K context configuration. New code measured 344→365 tok/s and copy-heavy edits 458→625 tok/s. The longest documented cold prefill was 104,690 input tokens. These are not 256K results or a throughput target for stock v2.9.0.
- [AI Run Lab][airunlab] reported about 325 tok/s in code and 218 tok/s in prose on stock 2.5.0 with davetha MX3.2, two slots and a 131,072-token configured limit. A [modified Qwen4 artifact's publisher][long-run] reports 448,228 and 1,040,155 actual input tokens with 1,024 generated on one R9700 and int8 KV. That supports the hardware and architecture choice, not the exact stock artifact, one-slot profile, or tool quality. No published report qualifies the locked artifact against this plan's gate.
- [Issue #1117][draft-issue] reports history-dependent output errors with adaptive DFlash2 on the same-named IQ4R file and stock v2.9.0 on `gfx1201`; the reporter's draft-off and fixed-depth controls did not reproduce the issue. Follow-up tests report occasional cold divergence too. **Start with speculation off.** If testing later, qualify explicit depth 3 with `draft-window: fixed` and a depth-7 control. Do not enable adaptive by default.
- Disk placement applies only to the ~19 GiB **PLE table**, not expert weights or KV. Avoid expert disk-tiering, KV streaming, and a nondefault prefill span in the first profile. [#1125][queue-issue], [#1162][tier-issue], and [PR #1150][kv-pr] describe issues in those paths under other reported configurations. Do not infer either a failure or a fix on the target from them. [QSA][qsa] also allocates a separate block-key index; include it in the memory ledger.

## Implementation

1. **Runtime and image.** Add the Radiance family, a tracked v2.9.0 release, and a minimal derivative of the manifest-pinned upstream image. Clear the upstream `radiance` entry point so the launcher can select preparation-independent checks or the serving command. Use the stock native tools and BusyBox; do not add Python, a ROCm rebuild, or a parallel Compose lifecycle. Support the pinned recipe build path without adding an upstream release resolver or unverified standalone trial support.
2. **Preparation.** Pin the exact model file in the recipe lock. Use the launcher’s independent Prepare flow with a host-side download into a shared model bundle. Check size and SHA-256 before atomic publication, use existing lifecycle locks, and keep valid bytes and receipts intact on cancellation or failure. Reuse verified local bytes without network; full checksums belong to explicit preparation and verification, never dashboard refresh. Keep the model read-only in the serving container and give Radiance an absolute local path, not a model repository ID. Diagnostics must distinguish absent, invalid, and unavailable observations.
3. **Launcher.** Register `radiance` / `radiance`. Use the installed runtime’s shell entry point and the normal managed identity, logs, loopback host publication, and stop behavior. Bind `0.0.0.0:8090` inside the container only. Bind numeric UID/GID, `/dev/kfd`, the selected DRM render node, and GPU groups. Select and verify `gfx1201` via device identity and `ROCR_VISIBLE_DEVICES`, not by assuming host ordinal zero. Render native settings per instance with validated options and no mutation during dry-run. Record `config/radiance.yaml` in instance configuration facts. Hide or reject unsupported vision, API monitor, and accelerator choices. Do not copy host networking, host PID, unconfined seccomp, or `--privileged` from deployment examples.
4. **Initial profile.** Use `tp: 1`, `max-num-seqs: 1`, `max-model-len: 266240`, `max-num-batched-tokens: 2048`, `kv-cache-dtype: i8`, `ngram-placement: disk`, `mm-max-patches: 0`, `checkpoint-slots: 0`, and `num-speculative-tokens: 0` in the sole model entry. Keep experts and KV resident. [Tagged configuration][config] and [plugin code][vision] confirm the text-only setting keeps the vision tower off-card. Measure the PLE path and record buffered I/O fallback rather than weakening container security by default. Checkpoint slots do not disable all forms of prefix reuse.
5. **Docs and tests.** Document the runtime/recipe and installed usage. Add CPU tests for discovery, exact image and configuration argv, device selection with fixture inventory, shared model receipts and interruption, fail-closed offline Start, unsupported controls, read-only diagnostics, and unaffected existing runtime contracts. Run `bash scripts/check.sh`, including generated docs and screenshots. Do not ship a Pi preset before validating streamed tool arguments.

## Workstation qualification

Run these checks only with explicit workstation authorization. Budget roughly 40.52 GiB for the IQ4R artifact and space for a possible temporary copy, image, and logs. Use local SSD/NVMe. The [image][docker] includes ROCm 10.1 userspace; verify that the actual host driver and GPU identity are compatible.

- **Image/device:** Run a bounded no-model GPU probe using the stock [kernel fixture][kernels] and `rad-kbench --fixture /opt/radiance/share/radiance/kernels.rkb --kernels libr4d:libref --op rmsnorm --no-cache --verbose`. Require success and a passed `libr4d` case; a reference-only pass or skipped case is insufficient. Verify device identity and actual fixture/output behavior on the image, including no-GPU and wrong-device negative cases. End and verify termination of an expired probe. `--check` parses configuration but is not a GPU probe.
- **Model/API:** Verify the locked `.rad` checksum, use `rad-info --meta` to check architecture, drafter and metadata, and run `radiance --config … --check`. Start via the launcher. Check `/health`, the expected ID in `/v1/models`, OpenAI chat and SSE, and tool-call and structured-output turns including streamed arguments. Capture the memory ledger for weights, KV, QSA, scratch, PLE, and recurrent state.
- **256K gate:** Ramp uncached 32K and 128K, then use [the token count endpoint][guide] and actual usage to confirm 262,144 formatted input tokens. Generate at least 512 measured output tokens. Separately test exact recovery of unique sentinels near the beginning, middle, and end **at full length**, with representative code and tool history. Verify no truncation, context clamping, silent fallback, or unintended spill. Repeat cold and warm and record VRAM, RAM/page cache, disk/swap, TTFT, prefill and decode rates, finish reason, image/model identities, and graceful stop/restart. Qualify a drafting profile independently. If IQ4R does not fit, isolate the allocation and try the separately pinned IQ3R without lowering the advertised target. Do not claim 256K from a configuration check or an unverified publisher estimate.

[radiance]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0
[tag]: https://codeberg.org/api/v1/repos/StillDeadcode/radiance/git/tags/5a08bf1b706b3c100b47f8197b328c15bf0aebec
[registry]: https://hub.docker.com/v2/repositories/stilldeadcode/radiance/tags/2.9.0
[qwen]: https://huggingface.co/Qwen/Qwen4-35B-A3B/blob/c06f0c19d9411aba77f8d5948f69ae825c7161cb/config.json
[tree]: https://huggingface.co/api/models/StillDeadcode/qwen4-35b-a3b-iqr-v4/tree/d9d4be884da6da7b7b80cdc77fd3de6c38202bee
[card]: https://huggingface.co/StillDeadcode/qwen4-35b-a3b-iqr-v4/blob/d9d4be884da6da7b7b80cdc77fd3de6c38202bee/README.md
[benchmark]: https://github.com/Spizzerp/qwen4-35b-a3b-r9700-radiance/blob/f084ae60e6f647487465dc96fa483ebe1ee1ae0e/docs/RESULTS.md
[airunlab]: https://airunlab.com/en/local-ai/qwen4-radiance/
[long-run]: https://huggingface.co/NeuralNotwerk/Qwen4-35B-A3B-Uncensored-Heretic-v2-Radiance-U3experts-BF16ngram-DFlash2-1M-R9700/blob/c6830ac20cdd51cc3331ebdcd4e0e2d7ff409ad5/README.md
[draft-issue]: https://codeberg.org/StillDeadcode/radiance/issues/1117
[queue-issue]: https://codeberg.org/StillDeadcode/radiance/issues/1125
[tier-issue]: https://codeberg.org/StillDeadcode/radiance/issues/1162
[kv-pr]: https://codeberg.org/StillDeadcode/radiance/pulls/1150
[qsa]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0/docs/QSA.md
[config]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0/core/config.cpp
[vision]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0/arch/qwen4exp_fp8/qwen4exp_fp8.cpp
[docker]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0/docs/DOCKER.md
[kernels]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0/docs/KERNELS.md
[guide]: https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0/docs/GUIDE.md

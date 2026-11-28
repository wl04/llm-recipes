# Automate ComfyUI runtime upgrades

Support ComfyUI in `python3 scripts/upgrade_runtime.py` with the same candidate, resume, adoption, and rollback workflow used for Strata and ExLlamaV3/TabbyAPI. Keep `python3 scripts/build_runtime.py` usable independently, with the same release selection, local tagging, build receipt, and model-free GPU check for all three runtimes.

The first implementation upgrades **ComfyUI and its Python dependency overlay** while preserving the selected AMD image digest and its Python, ROCm, Torch, and torchvision versions. Changing the AMD stack is a separate upgrade: a registry tag alone doesn't establish the bundled torchvision version, and the AMD and resolver-only CPU wheel versions can differ. Keep automatic publishing, automatic adoption, and model changes out of scope.

## Command contract

Run from the repository checkout. For ComfyUI, the runtime ID and current recipe ID are both `comfyui`.

| Command | Result |
| --- | --- |
| `python3 scripts/upgrade_runtime.py comfyui --prepare-only` | Stage the latest stable upstream release without Docker, GPU access, or model downloads. `--release vX.Y.Z` selects an exact stable tag. |
| `python3 scripts/upgrade_runtime.py comfyui --resume <key> --image-only` | Build or reuse the candidate image and run the embedded image and HIP check. No checkpoint is needed. |
| `python3 scripts/upgrade_runtime.py comfyui --resume <key>` | Run full generation and persistence checks using the saved pins. Without a stage flag, a fresh invocation resolves and runs the same full check. |
| `python3 scripts/upgrade_runtime.py comfyui --adopt <key>` | Require fresh matching verification evidence, then adopt the candidate locally through the existing installed selection mechanism. |
| `python3 scripts/upgrade_runtime.py comfyui --delete <key>` | Discard a trial or roll back the local selection using existing ownership and in-use guards. Never delete live ComfyUI data. |

For ComfyUI, omit AMD overrides or use `--pytorch current`; reject an explicit ROCm or Torch version with an actionable message. A missing checkpoint only blocks the full check: print the existing explicit preparation command (`python3 scripts/check_comfyui.py --prepare`) and how to resume. Do not download weights on behalf of the upgrade. Keep Strata and ExLlamaV3 flags and behavior unchanged.

## 1. Resolve immutable release inputs

- Add an explicit ComfyUI path to [`upgrade_runtime.py`](../../scripts/upgrade_runtime.py) for release resolution, grouping, and checkpoint validation. Use the `Comfy-Org/ComfyUI` stable release tag, resolve it to a commit, and hash the source archive. Use the `sources["ComfyUI"]` lock entry; it is not the lowercase launcher engine ID. Update both the locked ComfyUI version and the candidate runtime descriptor.
- Read `requirements.txt` from the verified source archive. Reuse the selected dependency lock when its inputs still match. Otherwise compile a hashed Linux/amd64 Python 3.12 wheel lock with [`uv pip compile`](https://docs.astral.sh/uv/reference/cli/#uv-pip-compile), using the selected base's Python version and the current resolver-only Torch and torchvision requirements. Prefer compatible pins from the selected lock. Validate upstream input before invoking the resolver: reject unreviewed indexes, requirement includes, and direct or local package sources. Refuse a lock with source builds, unpinned or unhashed entries, or replacements for AMD's framework packages. Test build imports with the actual AMD wheels; the CPU resolver pins are never installed in the image.
- Save the dependency inputs and lock in the candidate's release directory, along with the descriptor and `versions.lock.json`. Record the resolver version when compiling and hash the dependency lock into the build lock. Derive the candidate key and image tag from the release, retained AMD pins, dependency hash, and shared build fingerprint. Print the base digest even if an older lock has no `base_tag`.
- Extend the trial record and worktree staging in [`upgrade_strata.py`](../../scripts/upgrade_strata.py) to carry the exact text of the two dependency files as well as the existing JSON files. Validate that these paths are inside the selected ComfyUI release; refuse edits or missing bytes on adoption. `--resume` restores or verifies the saved files without resolving a new upstream release or recompiling dependencies. A Docker build may still fetch the pinned archive and wheels.

## 2. Keep the standalone builder on par

[`build_runtime.py`](../../scripts/build_runtime.py) already discovers `comfyui` and accepts the shared options. Its release context currently replaces only `versions.lock.json`. Extend that context assembly so an automated candidate builds from its own dependency lock, not the one at the root of `runtimes/comfyui/container/`.

- Keep the same CLI: bare `comfyui` builds the top-level tracked pins; `--recipe comfyui` follows that checkout's manifest; `--version <key>` builds the specified release independently of recipe selection. Use the candidate checkout to build an unmerged trial. `--tag` applies a local tag without changing the descriptor. Accept `--max-jobs` for CLI parity; it doesn't affect the wheel-only ComfyUI build.
- Overlay the release `requirements.lock` in the temporary context and validate it against `requirements_sha256` before Docker runs. Require the file for automated releases. Keep the existing release buildable using the shared lock only if its checksum matches exactly. Verify the saved build fingerprint before rebuilding a trial; do not quietly use changed Docker build inputs under the same candidate tag.
- Keep the standard build receipt, including actual image ID, base reference, and runtime lock SHA-256. `--check` runs the embedded image check by ID with AMD device access, no checkpoint, and no recipe data mounts. The upgrade path calls the same builder and refuses to reuse a tagged image with different embedded pins. Leave the Strata and ExLlamaV3 context layout unchanged.

## 3. Verify the candidate without touching live data

- Reuse the existing owned-container lifecycle and GPU preflight. Use a unique instance and an available host loopback port, confirm that the candidate image ID actually started, and stop only containers owned by the trial. Report conflicts rather than stopping another workload. Keep logs and the failed job details for diagnosis.
- Give the trial a fresh, separate data root for each verification attempt under the host data directory. Verify the locked checkpoint SHA-256 and stage it read-only using the existing artifact helpers (hard link or reflink; copy only with `--allow-copy`). Keep candidate `input/`, `output/`, `user/`, and cache separate from live state. A server trial writes no production workflows or database files.
- Reuse the readiness and generation functions in [`check_comfyui.py`](../../scripts/check_comfyui.py), not its fixed-recipe CLI or the OpenAI smoke test. Check `/system_stats`, then run the pinned smoke graph cold and warm. Require actual sampling and decode, valid 512 × 512 PNG files, and recorded elapsed times. Save a small input and a named workflow through the [native API](https://docs.comfy.org/development/comfyui-server/comms_routes). Recreate the owned container with the same trial data and verify that the input, workflow, and original PNG files are still readable.
- Bind the smoke receipt to the actual image ID, staged build and dependency locks, recipe configuration, graph, serving and smoke helpers, and the verified checkpoint identity. Record job timings, output paths, and startup diagnostics. Invalidate stale evidence when any of those inputs changes. `--prepare-only` and `--image-only` cannot qualify a candidate for adoption. Do not offer an OpenAI baseline command for ComfyUI.

## 4. Adopt and roll back safely

- Use the existing selection stack and installer lock. Revalidate the receipt, build files, and live checkpoint before switching selections. Require a ComfyUI-capable launcher snapshot; a `VERSION` stamp alone does not establish this. Keep adoption explicit and leave the candidate checkout available for the usual review and publication flow.
- Before adoption, require instances using that recipe's live data to be stopped. Snapshot its `user/` directory separately from the trial worktree so settings, workflows, and the database can be recovered if the new ComfyUI migrates them. Do not copy weights or overwrite an existing backup. Rollback restores the previous runtime selection; restoring the user-data backup is a separate explicit action so edits made after adoption are not lost.
- Skip versioned LLM preparation cleanup for ComfyUI. Retain the shared checkpoint, uploaded inputs, outputs, workflows, user-data backups, and useful logs. Only delete verified, trial-owned files or images, and keep the existing guards against deleting an in-use image, a published selection, or a trial under a newer overlay.
- When a published candidate is installed, retire its local selection only if the installed release matches the adopted descriptor, exact build-lock bytes, and dependency lock checksum. Test this with ComfyUI and preserve the installer's existing rollback behavior.

## Test and acceptance order

1. Start with CPU regressions for stable and explicit release resolution, invalid overrides, dependency changes and invalid inputs, deterministic trial keys, saved-pin resume, and model-free staging. Add tests for the standalone builder's default, recipe, release, tag, and `--check` paths; inspect the actual temporary context in a fake Docker build.
2. Exercise a fake native ComfyUI server and Docker lifecycle: wrong GPU or image ID, port conflict, node failure, timeout, cache hit, invalid PNG, persistence failure, and cleanup of owned containers only. Test stale-receipt refusal, adoption and rollback, retained live data, and installed selection reconciliation. Run `bash scripts/check.sh` and keep the existing Strata and ExLlamaV3 tests green.
3. On the Radeon RX 9070 XT, build a new stable candidate with `python3 scripts/build_runtime.py comfyui --version <key> --check` from its checkout. Resume the trial and confirm it reuses that image ID and exact pins. Run full acceptance and record Torch/HIP, attention and dynamic VRAM status, cold and warm times, and any VAE fallback. Adopt locally, reopen a saved workflow with its uploaded input after recreation, and verify rollback in a controlled test before publishing.

[Launcher upgrade guide](../launcher.md#upgrade-a-container-runtime) · [ComfyUI runtime acceptance](../runtimes/comfyui.md#workstation-acceptance)

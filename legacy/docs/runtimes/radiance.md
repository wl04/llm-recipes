# Radiance on AMD RDNA 4

The [Qwen4 IQ4R recipe](../../recipes/radiance-qwen4-35b-a3b-iq4r-v4/recipe.md) selects stock Radiance v2.9.0. The `linux/amd64` derivative pins the upstream platform manifest by digest. It uses the upstream ROCm 10.1 userspace and kernel plugins, without installing Python or rebuilding ROCm.

## Build and check the pinned image

Ordinary launcher **Prepare** can build the recipe image. To build it explicitly from the matching source checkout with the [development environment](../project-instructions.md#development-dependencies-and-checks) and run its model-free device check:

```bash
sudo -v
.venv/bin/python scripts/build_runtime.py radiance --recipe radiance-qwen4-35b-a3b-iq4r-v4 --check
```

The check runs the built image by immutable ID, without a model mount or network. It requires a passing `libr4d` device case for `rmsnorm_bf16`; a reference-only or skipped result fails the check. `radiance --check` validates native configuration instead and does not exercise the GPU. Radiance does not participate in standalone launcher Build Runtime jobs, latest resolution, scoped trials, or runtime upgrades.

Prepare and Start require the local image's build labels to match the tracked inputs. If a different image occupies the recipe tag, explicitly rebuild from the pinned recipe. Start uses the verified immutable image ID on the selected local socket. It checks the daemon identity before and after container creation and refuses to start when the checks disagree. If creation cannot be confirmed, the launcher retains a recovery record.

## Device isolation and service

Start requires exactly one AMD `gfx1201` GPU in the Linux KFD topology with a usable UUID and render node. An integrated GPU of another architecture does not count. The container runs as the operator's numeric UID and GID, with the supplemental groups of `/dev/kfd` and the selected render node. It receives those two devices and uses the selected ROCr UUID, not a host index. There is no privileged or host-network mode. The published port is loopback-only; do not expose this profile to a network.

The native profile loads an exact local `.rad` on a read-only bind. It allows one text sequence, i8 KV cache, disk-backed n-grams, and no drafting, vision, or checkpoint slots. The launcher can lower the context for controlled testing. Dry runs do not resolve live GPU identity or initialize a device.

## Qualification status

CPU checks cover pinning, command rendering, and preparation. They do not qualify the image, host driver, tool streaming, structured output, or a 256K prompt on an R9700. The [qualification plan](../plans/radiance-rdna4-integration.md) records the reviewed community evidence and specifies the device, memory, context, and correctness measurements needed for those claims.

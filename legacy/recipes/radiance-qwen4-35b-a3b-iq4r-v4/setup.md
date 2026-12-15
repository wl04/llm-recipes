# Prepare and serve Qwen4-35B-A3B IQ4R v4

Install the launcher as described in the [quick start](../../README.md#quick-start). Use a Linux AMD `gfx1201` host; qualification targets the Radeon AI PRO R9700 with 32 GiB VRAM. Expect a 43,512,446,976-byte model (~40.5 GiB), plus space for the image, cache, and logs.

## Prepare

```bash
recipe=radiance-qwen4-35b-a3b-iq4r-v4
llm-recipes prepare "$recipe" --dry-run
llm-recipes prepare "$recipe"
llm-recipes readiness "$recipe"
```

**Prepare** builds the pinned local image if missing, and downloads and verifies the exact `.rad` file. It never starts the server. Pass `--models /absolute/data-root` to each command to select a different root. A matching local file can be verified offline by running Prepare, without downloading a second copy. If Prepare reports a mismatch, move the damaged file aside and preview the plan again; Prepare does not overwrite an existing payload. The file lives in the shared `models/qwen4-35b-a3b-radiance-iq4r-v4/` bundle under the data root. The receipt lives under `recipes/<recipe-id>/prepared/`; removing the recipe leaves the shared model in place.

## Start

```bash
llm-recipes start "$recipe" --context 32768 --detach
llm-recipes logs "$recipe" --follow
```

Start at 32,768 context tokens for a first run. The API is at `http://127.0.0.1:8090/v1`; use `--port` to change the host port. When the model finishes loading, check the native server and the served ID:

```bash
curl --fail --silent --show-error http://127.0.0.1:8090/health
curl --fail --silent --show-error http://127.0.0.1:8090/v1/models
llm-recipes stop "$recipe"
```

Use `qwen4-35b-a3b` as the model ID. Drafting, vision, and the launcher API monitor are unavailable for this profile. No Pi settings are written. See the [Radiance runtime guide](../../docs/runtimes/radiance.md) for a model-free device check and the qualification limits.

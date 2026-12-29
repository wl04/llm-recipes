# Runtime contracts

A model can be registered without a runtime. A runtime can be built without a model. A profile joins compatible selections; saving it does not prepare, start or test them. The CLI and terminal use one [review and execution boundary](launcher.md#from-observation-to-execution).

## Runtime identities

| Identity | What it establishes |
| --- | --- |
| Family and release | The host adapter, serving engine, upstream version, supported interface and target platform. |
| Bundle | A trusted manifest digest and the complete verified inputs for one release. Installing the bundle does not execute helpers or build an image. See [R6](launcher.md#r6-independent-runtime-bundles). |
| Registry digest | An immutable registry object. Check the selected platform manifest, not just a tag or multi-platform index. A pinned base is not a prebuilt final image. |
| Installation | A verified image on a specific Docker daemon with immutable image ID and build or acquisition evidence. A tag, directory or matching name is insufficient. |
| Instance | Endpoint, daemon, full container ID, image, launch snapshot and actual bindings. Later profile edits do not change these. |

Runtimes lists exact packaged starters and registered releases. The launcher verifies packaged inputs against pinned manifest digests before review and publishes a sealed copy only under approval. Saved profiles still require a registered release. Comparison projects a switch and its impact on consumers without editing them. Show missing evidence as unavailable. There is no trusted latest feed or prebuilt final image provider. Do not resolve a branch tip or silently replace a pin. A catalog may propose compatible versions, never supply arbitrary host commands.

- **Automatic** can reuse a matching verified installation or propose a local build. Show the resolved source, strategy, access and costs before approval.
- **Build locally** uses the selected bundle and pinned inputs. Show any required base pull and network access. A failed pull cannot trigger an unapproved build. A missing build-only base does not by itself invalidate a proven installation.
- **Prebuilt** is blocked without a trusted compatible source. Publishing images is separate from local builds. Require dependency and vulnerability checks, a documented exception policy, provenance and license review, exact platform-digest tests and explicit release approval. Reuse build evidence only for identical inputs; refresh security assessments independently.

## Adapter capabilities

The supported bundles target Linux x86-64 and one `gfx1201` GPU. Compare [manifest digests and upstream inputs](../research/dependencies.md#strata) with an independently trusted source. A supported adapter does not imply a successful workstation run.

| Adapter | Required evidence and limits |
| --- | --- |
| Strata v0.2.33 and v0.2.28 | Supported GGUF v3 metadata, complete shards and tensor layout. Verify packing, expert spans and derived outputs. Gate vision, projector conversion and MTP on exact compatible inputs. Text-only operation needs no projector. Keep the container helper closure compatible with Python 3.12. |
| TabbyAPI with ExLlamaV3 v1.7.4 and v1.6.7 | TabbyAPI serves; ExLlamaV3 supplies inference. Check dense Qwen3 or Llama text layouts, safetensors spans, EXL3 quantization evidence and tokenizer. Bind any draft to tokenizer and vocabulary. Distinguish native artifacts from reviewed GPU conversion. No vision. |
| Radiance v2.10.1 and v2.9.0 | Pinned RAD size and SHA-256, not filename recognition. One text slot, i8 KV cache, no draft or vision. Streamed-layer and resident-weight estimates are projections. No latest resolver. |

See [model import and acquisition](../commands.md#local-import-and-acquisition) and [runtime registration](../commands.md#runtime-registration-and-provisioning) for supported inputs and staging. [Paiton on RDNA4](../research/paiton-rdna4.md) is an unqualified research candidate, not a supported option.

## Models and preparation

1. **Import.** Inspect one source folder or one complete set of explicit paths. Show metadata, complete variants, exclusions and proposed destinations before approval. Bind the chosen set to file identities and verify all transfer receipts before registration. Ordinary GGUF and SafeTensors weights do not require full-file hashing. Hash tokenizer sidecars for draft compatibility. Verify the exact sizes and content pins of Radiance RAD, Strata BF16 projectors and Strata MTP tensors. Move and Hard link require compatible filesystems. Pinned Hugging Face snapshots allow Copy or Symlink only. Never overwrite a destination. Recheck links and identities before use; a filesystem identity is not a content pin.
2. **Pin.** Require exact public HTTPS inputs with safe unique filenames, byte counts and SHA-256 values. No credentials, redirects, moving revisions or implicit Hub access. A Git ID, ETag or cache hit does not prove content. Pinning projector metadata does not authorize acquisition. Bind managed partials to the store, physical identity and expected content. Serialize writers by digest, validate resumed ranges and verify complete bytes before no-replace publication. Preserve evidence across a disk-full failure or interrupted publication. Never adopt a partial as an external model.
3. **Select.** Bind a profile revision to exact model and optional asset roles, release, device, settings and any explicit installation. Validate typed settings, units, ranges, all prerequisites and unsupported combinations. Check engine, layout, context, optional roles, conversion route, device, driver and memory evidence. A compatible source may need conversion; an unknown is not a positive match. Keep explicit choices on refresh and use optimistic revision checks on save.
4. **Estimate.** Recalculate for context, concurrency, placement, cache, draft and vision. Separate resident weights, KV, buffers, offload, host memory, peak disk and safety margin. Count shared allocations once. Include staging and partials in peak space, not verified content. Label measured, calculated, exact and unknown values with assumptions, confidence and freshness. A predicted overrun is a warning; missing critical evidence blocks approval. Rank only eligible variants. Applying a preset is explicit and shows the effect on overrides.
5. **Plan.** The same planner produces the preview, per-resource impact and executable dependencies. Expand only requested features. Explain required, missing, incomplete, verified, stale, disabled and unknown inputs. Deduplicate exact identities, reject cycles and bind each future output to one approved producer. A consumer needs that producer's verified receipt, not a mutable tag or a directory found later. Key derived artifacts by inputs, converter identity and relevant settings.
6. **Recheck.** Compare revisions, source files, settings, closure, device, endpoint, access and claims at admission and before effects. Accept an identical result from another writer only where reuse is approved. A rename does not require conversion. A port change affects relaunch, not the weights. A feature change invalidates dependent preparation and verification, not unrelated outputs. Preserve running snapshots. See [preparation and retry](../commands.md#preparation-and-retry).

For example, a Strata vision profile may have a verified GGUF but lack an image and projector. Review the exact build, projector download and conversions together. The projector conversion depends on **both** verified bytes and the image. Verification is an additional scope. Disabling vision removes its prerequisites; offline mode never silently disables a feature. Test fresh, complete, corrupt, changed, interrupted and concurrent cases.

Portable profiles contain versioned, allowlisted requirements and settings. Exclude local IDs, paths, ownership, credentials and download URLs. Import creates a draft with local matches or unresolved roles, never a saved profile or execution. Duplicating a profile does not duplicate weights. See [local profiles](../commands.md#local-profiles).

## Execution and evidence

- **Access.** Resolve a local Docker endpoint, daemon identity, effective access route and selected GPU. Try direct access first; only denial permits the noninteractive privileged route. Authentication is explicit and foreground only. Use the system `sudo`; disable timestamp renewal with traditional sudo, and let `sudo-rs` manage its own cache. Use the reviewed route for the actual command and verify identity on receipt. Keep argument arrays, timeouts and bounded, redacted output. A changed daemon, replaced container or lost access requires fresh evidence, not a guessed outcome.
- **Build configuration.** Give Buildx fresh writable state outside the build context. Direct builds use a private directory under `/tmp` and remove it after use. For cached access, only the privileged Docker command may create its configuration under a protected, root-owned `/run`. Do not load CLI plugins from a user-writable path or add a privileged cleanup command. Never reuse these paths. Buildx metadata can remain until the system clears `/run`. Store only known error categories and exit status from failed commands, not raw output.
- **Isolation.** Dry run, review and dispatch share the redacted launch specification, including device nodes, arguments, mounts, network and loopback port. Use non-root serving, minimum verified devices, dropped capabilities, no new privileges, read-only inputs, private writable space and no implicit pull. Isolate conversion output and disable conversion networking. A loopback binding restricts inbound access, **not** bridge egress. Refuse an isolation policy the target cannot enforce.
- **Offline.** Apply the same policy to both clients, workers, subprocesses and resumed work. Suppress remote discovery, transfers, pulls, network build inputs and tool updates. Permit approved local Docker operations, verified reuse and loopback API calls. Identify missing steps and require a new review for online work. Test with upstream access denied, both empty and populated caches.
- **Start.** Recheck prerequisites; never prepare implicitly. Distinguish creation, startup, loading, API availability and the expected model being advertised. A running container is not readiness, and readiness is not successful inference. Report only observed stages. Logs, Connect and Stop require the exact instance. Keep configured, advertised, verified and unknown client capabilities distinct. [Pi configuration](../clients/pi.md) has a separate review, private backup and [endpoint lifetime](launcher.md#r2-endpoint-lifetime).
- **Verify.** Request functional checks separately. A build may have zero verification targets. For several selected profile revisions on one installation, verify sequentially and retain per-target results. An additional target needs new approval. Bind evidence to the configuration, image, device, features and observation time. Test missing assets, unsupported combinations, bad digests, mount and argument parity, changed endpoints and failed smoke checks for each adapter.
- **Benchmark.** Lease the exact borrowed instance and endpoint exclusively, or review a temporary launch, GPU use and teardown. Never stop borrowed services. Verify identity before stopping an owned temporary service. An uncertain teardown retains claims. Validate streaming and usage before dispatch. Installation of the [optional tool](../research/dependencies.md#optional-betterbench) is a separate offline Job, not an automatic part of a run.
- **Results.** Providers describe presets, plan execution and interpret fresh, bounded native output. Record tool version, schema, corpus, requested and completed phases, identities, sample counts, units, token-count source and errors. Check finite metrics; distinguish complete, partial, failed, cancelled and unsupported evidence even on exit zero. Retain unrecognized evidence without inventing metrics. Chunks are not tokens. Offer private [report export](../commands.md#optional-benchmarks-and-reports) without automatically opening HTML. Monitor samples host and selected GPU resources independently; missing telemetry is not zero or per-process attribution.

## Product acceptance

These checks apply across interfaces. For release evidence see [release acceptance](launcher.md#release-acceptance) and the [terminal matrix](terminal.md#acceptance-matrix).

| ID | Observable check |
| --- | --- |
| A1 | Doctor distinguishes a denied probe from a missing resource. |
| A2 | Actual bindings, mounts, devices and access match review. |
| A3 | Context and concurrency changes recalculate fit; unknown is not zero. |
| A4 | A failed pull cannot start an unapproved build. |
| A5 | Renaming a profile preserves derived artifacts and running snapshots. |
| A6 | Both clients reject unsupported settings combinations. |
| A7 | A replaced resource loses readiness without implicit repair. |
| A8 | Import a pinned Hugging Face commit via Copy or Symlink, preserving logical filenames and cache blobs. Refuse Move and Hard link. |
| A9 | Local operations work with upstream access denied. |
| A10 | Container startup alone cannot establish readiness. |
| A11 | Two instances cannot silently redirect each other's clients. |
| A12 | Dry run matches the redacted execution specification and starts nothing. |
| A13 | Portable profile import into a fresh store creates a draft, not a Job. |
| A14 | Explicit overrides survive refreshed recommendations. |
| A15 | Comparison lists affected profiles without switching them. |
| A16 | A new offline user can import a local model without a mandatory profile wizard. |
| A17 | Explain a missing optional asset and reuse verified inputs on retry. |
| A18 | Refuse untrusted images. Gate image publication separately from local builds. |

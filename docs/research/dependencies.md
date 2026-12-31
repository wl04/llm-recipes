# Dependencies and release evidence

Use the [project manifest](../../pyproject.toml) for direct dependencies and the [locked runtime export](../../requirements-runtime.txt) for distribution checks. The pins below identify the inputs examined. They are not independent authentication or proof of workstation compatibility.

## Dependency policy

- Build the pure Python package with `uv_build` 0.11.20. Keep the CPython 3.14 host limited to direct dependencies `platformdirs`, Rich and Textual. Path discovery does not establish ownership, mount identity or available space. Measure terminal cells with Rich and use Textual's public controls, workers and Pilot.
- Prefer frozen records, enums, narrow protocols, `argparse`, TOML settings, JSON exchange, `sqlite3` and explicit transactions. Keep one Docker CLI boundary with argument arrays, bounded output, cancellation and timeouts. Neither an async database wrapper nor a queue can establish whether a remote build stopped.
- Keep development tools, the Python 3.12 Strata helper closure, container dependencies and optional benchmark tools separate. Do not import tool or container libraries into the host. Use PyYAML only for a real native YAML boundary and `packaging` only for Python distribution versions, not arbitrary upstream tags. Neither is a direct host dependency.
- Keep Hypothesis 6.173.3 and sortedcontainers 2.4.0 development-only. A `packaging` 26.3 probe accepted `v1.0.1` and `26.12.1.1`, identified `1.1rc1` as a prerelease and rejected `rocm7.0-gfx1201`. Parsing a version does not establish runtime compatibility.
- Obtain approval before adding or upgrading a dependency. Record the concrete problem, alternatives, resolved dependency delta, licenses, provenance, Linux x86-64 wheel availability, cold startup, failure cases and fallback. For transfers also measure interrupted bytes, temporary space and cancellation latency. For metadata measure bytes read, peak memory and startup separately from content hashing.

A local Python 3.14.8 probe with SQLite 3.53.4 enabled foreign keys outside a transaction and rolled back DDL with explicit SQL. It did not establish cross-process behavior. Retain the rollback journal unless measured contention warrants [WAL](https://sqlite.org/wal.html), the target filesystem supports it and the deployed SQLite includes the WAL-reset fix or a documented backport.

## Design references

Use public interfaces and failure scenarios to identify needs. Write original services, UI, schemas, tests, fixtures, defaults and tuning data. Do not copy, translate, vendor or adapt another application's implementation, assets or catalogs. Check provenance, behavior and fit before reusing repository material. Preserve licenses and attribution.

| Reference | Requirement for our implementation | Explicit boundary |
| --- | --- | --- |
| [AI Sandbox Factory](https://github.com/kyuz0/ai-sandbox-factory/tree/351f725d7dc19cd20619fcaf7090c64090cc0709) | Reviewed prebuilt versus local sources, change impact and portable settings | No sandbox manager, copied manifests or silent fallback builds. |
| [AI Toolbox Cockpit](https://github.com/kyuz0/ai-toolbox-cockpit/tree/7a3187420410ccc2de46e8bf68910adbee313dff) | Backend-specific settings, acquisition versus readiness, qualified recommendations | No transferred hardware presets, catalogs, source, widgets or new runtime families. |
| [LM Studio](https://lmstudio.ai/docs/cli/local-models/load), [AMD Toolbox estimator](https://github.com/kyuz0/amd-strix-halo-toolboxes/blob/main/docs/vram-estimator.md) | Estimate capacity at several contexts before launch | Distinguish dedicated VRAM from unified memory. No silent adjustment or unverified constants. |
| [Pi Local Model Manager](https://github.com/kyuz0/pi-local-model-manager/blob/main/docs/configuration.md) | Compatible served IDs, capability metadata and optional client discovery | No mandatory extension, Node dependency, broad port scan or competing file writers. |
| [Lemonade](https://github.com/lemonade-sdk/lemonade), [LlamaStash](https://github.com/llamastash/llamastash), [RamaLama](https://github.com/containers/ramalama) | Hardware diagnostics, guided empty state and restricted execution | No automatic host fixes or changes to the supported container engine. |

## Manifest validation

Decision: use explicit closed-record validation in `domain/json_input.py`. No Pydantic runtime dependency. Target: CPython 3.14.8, Linux x86-64. A binary-only uv install from PyPI in a disposable environment resolved Pydantic 2.14.4 and pydantic-core 2.50.5 (MIT; Pydantic project), annotated-types 0.8.0, typing-inspection 0.4.5 and typing-extensions 4.16.0. The last is already in the host closure. Native wheels installed successfully. Median of five new processes: launcher `--help` 34.0 ms, separate interpreter importing `BaseModel` alone 40.6 ms. These are local observations, not budgets.

The strict nested two-shard prototype used `extra='forbid'`, `allow_inf_nan=False` and `hide_input_in_errors=True`. Both approaches accepted positive sizes and rejected a boolean, string, infinity and unknown shard key. Pydantic located the failing shard but included the untrusted extra key in the location. The bundle `Literal[1]` rejected interface 2 but accepted `true`; require an exact integer type before version checks. Duplicate keys, bounded JSON, redaction, trust and cross-file invariants still require separate checks. The prototype did not remove enough parsing to justify the extra closure. See `tests/contracts/test_ingress.py` for negative cases.

## Transfer and metadata

On Linux x86-64 CPython 3.14.8, a disposable binary-only uv environment resolved `huggingface_hub` 2.7.0 (Hugging Face, Apache-2.0) and `gguf` 0.19.0 (llama.cpp, MIT) from PyPI. The combined trial had 21 distributions, including native `hf-xet` 1.8.2 and NumPy 2.5.5, plus PyYAML 6.0.5, HTTPX2 2.18.1, requests 2.34.2, fsspec 2026.9.0, filelock 4.6.1 and tqdm 4.70.1. Neither package enters the host closure. Median of five fresh processes with one BLAS thread: launcher `--help` 34.2 ms; separate `HfApi` and `hf_hub_download` imports 106.6 ms; `GGUFReader` import 56.8 ms.

With offline mode, telemetry and implicit credentials disabled, a mocked `model_info(files_metadata=True, token=False)` returned a pinned commit, LFS SHA-256 and a separate Git blob ID with no content SHA-256. No authorization header was sent. Selective local-only `hf_hub_download` returned a deliberately corrupt cached blob through a snapshot link. Do not trust a cache hit, Git object ID or ETag. Prefer explicit HTTPS inputs with pinned integrity, no implicit tokens and verified byte ranges. Unresolved repositories and Xet transfers are unsupported. Actual upstream behavior and gated credentials need operator testing.

The GGUF trial used a writer-generated synthetic 8,388,736-byte F32 container. Reader inspection took 0.295 ms after import, process peak RSS 40,944 KiB. The data offset was 128 bytes, with 64 KiB of mapped pages resident (not an exact physical I/O count). SHA-256 consumed the entire file in 3.757 ms. Our bounded metadata reader requested 115 bytes in 0.055 ms with 20,092 KiB process peak RSS. The SDK and local checks identified the same two-part F16/F32 layout, tokenizer and architecture. Corruption, truncation, absent weights and excessive tensor counts raised `ValueError` or `IndexError` in the SDK. Shard completeness and cross-file consistency still require independent checks. Use a bounded v3 header subset with explicit unsupported representations, not a general reader or a weight loader. See `tests/models/test_discovery.py`.

A metadata-only first GGUF shard may end after its complete header or at the next alignment boundary. Tensor-bearing shards still require exact tensor extents. The pinned llama.cpp [type IDs](https://github.com/ggml-org/llama.cpp/blob/3cf03257f219afbe7334045ff7c6a06ac68c627d/ggml/include/ggml.h) and [block definitions](https://github.com/ggml-org/llama.cpp/blob/3cf03257f219afbe7334045ff7c6a06ac68c627d/ggml/src/ggml-common.h) specify 256 elements in 82 bytes for `IQ2_S` (22) and 64 elements in 18 bytes for `Q2_0` (42). These sizes verify file layout, not runtime compatibility.

## Docker build estimates

The [base size records](../../src/llm_recipes/infrastructure/images/layers.py) identify Docker Hub manifests by exact reference and platform. To audit a pin, hash the raw registry manifest against the bundle's base digest. Verify the referenced configuration digest and its `linux/amd64` platform. Sum compressed layer descriptors once per digest. The Radiance, ROCm dev and ROCm PyTorch bases contain 460,016,955, 9,458,617,209 and 12,518,961,170 layer bytes respectively. Only the two ROCm bases overlap: layer `sha256:26538842dfbfed820e62531e047bc6cfd3359a7e0a52f59c1a951ccc6ca787fe` accounts for 29,793,223 bytes. Recheck all overlaps when changing pins. No runtime registry query is necessary.

The storage observation uses the reviewed engine's Docker root. For the overlayfs snapshotter it checks the system containerd socket, service arguments and configured storage root. It rejects configuration changes after service startup, including removal of a default configuration. Unsupported or ambiguous setups, including configuration imports, do not establish image storage capacity. Local filesystem observations use available blocks, not total free blocks or a reservation. These observations do not enter the approval digest.

## Strata

The host does not import container tools. The `linux/amd64`, `gfx1201` bundles use a source lock and two hash-pinned Python dependency locks. Stage only audited inputs from a matching runtime directory. Compare the separately trusted `manifest.json` digest before approving materialization.

| Strata release | Manifest SHA-256 | Source pin |
| --- | --- | --- |
| v0.2.33 (packaged) | `d95dc36ce5d53c90523297871355d51884e0474a630b03afce62ffe116a536a8` | [Strata](https://github.com/Niko1221/Strata/tree/4f07a6b1821ddb9f367ed113d68341d7761b1ceb) |
| v0.2.33 (runtime symlink in vision build) | `fe0fa22683379362fa8d8a8818e9b90199abeea336832ff6ff942b3270a84768` | [Strata](https://github.com/Niko1221/Strata/tree/4f07a6b1821ddb9f367ed113d68341d7761b1ceb) |
| v0.2.28 | `319a84e41f84adb9a32ab1320a1c5d6efcec9622b674ff6b87e6de802fb787a5` | [Strata](https://github.com/Niko1221/Strata/tree/e654c31512de7dce66cd767c210ffb28d8e26fb9) |

For a fresh v0.2.33 build, use `runtimes versions FAMILY` to match the packaged manifest digest above. Select its release ID for `runtimes build RELEASE`. The `fe0fa226…` bundle configures vision through a symlink, so CMake cannot find `engine/cmake/strata_symbols.cmake`. Retrying that release uses the same recipe. Registering the packaged bundle preserves the other release and does not switch saved profiles.

Ubuntu package repositories and the Python package index remain network inputs during a build. The bundle is not evidence of an installed image or a byte-reproducible OS environment.

The [pinned GGUF writer](https://github.com/ggml-org/llama.cpp/blob/3cf03257f219afbe7334045ff7c6a06ac68c627d/gguf-py/gguf/gguf_writer.py) and [Strata converter](https://github.com/Niko1221/Strata/blob/4f07a6b1821ddb9f367ed113d68341d7761b1ceb/terminal/tools/iq_pack.py) provide interface evidence. Synthetic tests check split metadata, tensor geometry, expert spans, dense index rows, pool allocation and shard offsets. They cannot establish numerical equivalence, real model fit, GPU execution or upstream build success. Python 3.12 helper tests use simulated package and converter commands; they neither install the container dependencies nor fetch sources.

## TabbyAPI and Radiance

The verified staged `manifest.json` SHA-256 values for `linux/amd64`, `gfx1201` are:

| Adapter | SHA-256 | Upstream evidence |
| --- | --- | --- |
| TabbyAPI / ExLlamaV3 v1.7.4 | `a1cfdf59e516fa8b4d9e1310e6988949853183f349f545c547517b857ea1a604` | [TabbyAPI](https://github.com/theroyallab/tabbyAPI/tree/8f92fac5d9307bf1e09668c3715b32ff46ad0333), [ExLlamaV3](https://github.com/turboderp-org/exllamav3/tree/813d9d3f13379770e260b9178a465fcb75ddf6fc), ROCm 10.2.0, PyTorch 2.15.0, Python 3.12 |
| TabbyAPI / ExLlamaV3 v1.6.7 | `c2c67225eee563acf8fd9faa262cfe9f4342d6224f2f37ee203a95aa9a77798a` | [TabbyAPI](https://github.com/theroyallab/tabbyAPI/tree/8f92fac5d9307bf1e09668c3715b32ff46ad0333), [ExLlamaV3](https://github.com/turboderp-org/exllamav3/tree/8c593e4e5c88da76a4aaf8f1b1838bb7c1fce4e0), ROCm 10.2.0, PyTorch 2.15.0, Python 3.12 |
| Radiance v2.10.1 | `071f9821485d201a7ec6fd553a846e8ee12322af3d3d198efcac2698963bfeff` | [Radiance](https://codeberg.org/StillDeadcode/radiance/src/commit/fb0b4a3cfdf4f810592f1bdb3d02dd1f10fa8949), ROCm 10.1, `docker.io/stilldeadcode/radiance@sha256:50b818f14d8e54b01948386863575f2a17ca12cd9d0cc19d6ed13c1cdc3f5a85` |
| Radiance v2.9.0 | `87963e2ce7dcef504d2fdbeb59883fdb08877bb4a3a0e097e2a8b5fbd65b4fc7` | [Radiance](https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0), ROCm 10.1, `docker.io/stilldeadcode/radiance@sha256:e89e74c1905f7ec25c75a37af7921d4cc0859ee003ac391edb5cb974c5e6df13` |

The TabbyAPI bundle version tracks ExLlamaV3. TabbyAPI uses a separately pinned commit because it does not publish stable release tags. The checked-in sources stage Strata v0.2.33, TabbyAPI / ExLlamaV3 v1.7.4 and Radiance v2.10.1. Staging and simulated provisioning evidence do not qualify these images on a physical workstation.

TabbyAPI uses pinned source archives and a separate container dependency lock. EXL3 compatibility requires physical projections, dimensions, quantization evidence and tokenizer files. Synthetic tests use small tensors, not real weights. The [Radiance model pin](https://huggingface.co/StillDeadcode/qwen4-35b-a3b-iqr-v4/tree/d9d4be884da6da7b7b80cdc77fd3de6c38202bee) is `qwen4-35b-a3b-iq4r-v4-df2.rad`, 43,512,446,976 bytes, SHA-256 `22a77600f3848e6697bef8ca68754bc30a5f8e51a539c4a38ae07a61c35d2c43`. The card's streamed layers and projected resident weights are inputs to estimates, not a GPU measurement. Installed CPU fixtures substitute a small test pin in the test process only.

## Optional BetterBench

[BetterBench v26.12.1.1](https://github.com/GGZ14/BetterBench/releases/tag/v26.12.1.1), Apache-2.0, [revision `2e6e42a0d8257c3777d11a6e98a6697edad3d822`](https://github.com/GGZ14/BetterBench/tree/2e6e42a0d8257c3777d11a6e98a6697edad3d822), corpus 1.0, results schema 2. Release metadata shows no immutable release asset or signed tag. No matching PyPI release was found. Do not trust a version string, an installation script or an editable checkout. Build the pure wheel independently from that audited revision in an isolated build environment with reviewed build tools. The launcher accepts two local files only:

- `betterbench-26.12.1.1-py3-none-any.whl`: validate 25 package files against the pinned Git inventory. SHA-256 of the canonical sorted `[path, Git blob ID]` pairs: `f32b1ea0c61134a591eebcb32d542297b4840d191ac58080aeb3b2510500fd0a`. Check wheel metadata, entry point and RECORD separately. Review the SHA-256 of the actual operator-built archive.
- [`numpy-2.5.5-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl`](https://pypi.org/pypi/numpy/2.5.5/json), SHA-256 `c48960d420e90cf305cb1fde0d4e6082cc90512cda87a9acf0b6e04e91cf4abe`. This is the only runtime dependency, outside the host closure.

The installer uses a copied interpreter, no pip bootstrap, and pinned offline uv with no index or dependency resolution. It verifies installed bytes, version and CLI options before publication. The consumer invokes the CLI with update checks and HTML disabled. A private directory lock survives worker exit while the trusted single-process tool keeps the inherited descriptor. The file size limit applies per file, not as a disk quota. This requires private local Linux storage and cooperating processes under a trusted account.

The staging receipt binds the approved step, effect intent and directory identity in SQLite and on disk. Publication requires [Linux renameat2](https://man7.org/linux/man-pages/man2/rename.2.html) with `RENAME_NOREPLACE` through the local C library. No ordinary rename fallback is safe. Trusted direct installer commands inherit an exclusive lock on the registered state directory through `pass_fds`. Recovery requires that lock, including after cancellation.

The CPU gate uses synthetic wheels, controlled runners and native-format fixtures. It does not prove a real operator build, upstream runtime compatibility or an actual workload. Verify the wheel pair, stream options, usage, skipped depths, output files and telemetry on each authorized workstation. The launcher does not bundle BetterBench or import its modules.

## Offline launcher and visual evidence

The kit builder checks `requirements-runtime.txt` against the locked non-development export. Each of the nine pure runtime wheels must match its locked filename, size and SHA-256. Online assembly uses only pinned `files.pythonhosted.org` URLs without redirects. The source distribution, launcher wheel, requirements and wheels are bound to the authenticated `release.json` digest. No public index is an installation authority. See [installation and trust](../operator-guide.md).

The isolated CPU check uses CPython 3.14, a copied environment without pip, and uv 0.11.20 with offline, binary-only local inputs. It checks installed distribution contents, command parity, activation, startup and uninstall. Two-client upgrade and rollback tests use synthetic clients with real SQLite. The stage is not relocatable. Storage and version management require a trusted account, cooperating writers and Linux advisory locks. Cleanup also requires [statx](https://man7.org/linux/man-pages/man2/statx.2.html) birth time and live mount IDs.

Textual and Rich render [nine synthetic screens](../operator-guide.md#terminal-reference) without a browser dependency. The drift check normalizes generated identifiers and removes remote font rules. For visual inspection, render the navigation graph (tested with Mermaid 12.4.1) and inspect rasterized SVGs. Neither Mermaid nor a rasterizer is required by the installed launcher.

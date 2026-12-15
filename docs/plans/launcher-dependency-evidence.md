# Launcher dependency trials

## B0 — manifest input

Decision: use explicit closed-record validation in `domain/json_input.py`. No Pydantic runtime dependency. Target: CPython 3.14.8, Linux x86-64. A binary-only uv install from PyPI in a disposable environment resolved Pydantic 2.14.4 and pydantic-core 2.50.5 (MIT; Pydantic project), annotated-types 0.8.0, typing-inspection 0.4.5 and typing-extensions 4.16.0. The last is already in the host closure. Native wheels installed successfully. Median of five new processes: launcher `--help` 34.0 ms, separate interpreter importing `BaseModel` alone 40.6 ms. These are local observations, not budgets.

The strict nested two-shard prototype used `extra='forbid'`, `allow_inf_nan=False` and `hide_input_in_errors=True`. Both approaches accepted positive sizes and rejected a boolean, string, infinity and unknown shard key. Pydantic located the failing shard but included the untrusted extra key in the location. The bundle `Literal[1]` rejected interface 2 but accepted `true`; require an exact integer type before version checks. Duplicate keys, bounded JSON, redaction, trust and cross-file invariants still require separate checks. The prototype did not remove enough parsing to justify the extra closure. See `tests/contracts/test_ingress.py` for negative cases.

The build backend and release builder are pinned to 0.11.20. The nine-package runtime installation excludes development dependencies. Hypothesis 6.173.3 and sortedcontainers 2.4.0 are development-only. Add PyYAML only with a native YAML consumer; use packaging only for Python distribution versions. Model provider and metadata trials belong to B2a.

## B2a — transfer and metadata

On Linux x86-64 CPython 3.14.8, a disposable binary-only uv environment resolved `huggingface_hub` 2.7.0 (Hugging Face, Apache-2.0) and `gguf` 0.19.0 (llama.cpp, MIT) from PyPI. The combined trial had 21 distributions, including native `hf-xet` 1.8.2 and NumPy 2.5.5, plus PyYAML 6.0.5, HTTPX2 2.18.1, requests 2.34.2, fsspec 2026.9.0, filelock 4.6.1 and tqdm 4.70.1. Neither package enters the host closure. Median of five fresh processes with one BLAS thread: launcher `--help` 34.2 ms; separate `HfApi` and `hf_hub_download` imports 106.6 ms; `GGUFReader` import 56.8 ms.

With offline mode, telemetry and implicit credentials disabled, a mocked `model_info(files_metadata=True, token=False)` returned a pinned commit, LFS SHA-256 and a separate Git blob ID with no content SHA-256. No authorization header was sent. Selective local-only `hf_hub_download` returned a deliberately corrupt cached blob through a snapshot link. Do not trust a cache hit, Git object ID or ETag. Prefer explicit HTTPS inputs with pinned integrity, no implicit tokens and verified byte ranges. Unresolved repositories and Xet transfers are unsupported. Actual upstream behavior and gated credentials need operator testing.

The GGUF trial used a writer-generated synthetic 8,388,736-byte F32 container. Reader inspection took 0.295 ms after import, process peak RSS 40,944 KiB. The data offset was 128 bytes, with 64 KiB of mapped pages resident (not an exact physical I/O count). SHA-256 consumed the entire file in 3.757 ms. Our bounded metadata reader requested 115 bytes in 0.055 ms with 20,092 KiB process peak RSS. The SDK and local checks identified the same two-part F16/F32 layout, tokenizer and architecture. Corruption, truncation, absent weights and excessive tensor counts raised `ValueError` or `IndexError` in the SDK. Shard completeness and cross-file consistency still require independent checks. Use a bounded v3 header subset with explicit unsupported representations, not a general reader or a weight loader. See `tests/models/test_discovery.py`.

## B3 — Strata container and file formats

The host does not import container tools. The separate `linux/amd64`, `gfx1201` bundle uses the v0.2.28 source lock and two hash-pinned Python dependency locks. Stage only audited inputs from the matching runtime directory. For this release the staged `manifest.json` SHA-256 is `319a84e41f84adb9a32ab1320a1c5d6efcec9622b674ff6b87e6de802fb787a5`. Compare a separately trusted digest before approving materialization. Ubuntu package repositories and the Python package index remain network inputs during a build. The bundle is not evidence of an installed image or a byte-reproducible OS environment.

The [pinned GGUF writer](https://github.com/ggml-org/llama.cpp/blob/3cf03257f219afbe7334045ff7c6a06ac68c627d/gguf-py/gguf/gguf_writer.py) and [Strata converter](https://github.com/Niko1221/Strata/blob/e654c31512de7dce66cd767c210ffb28d8e26fb9/terminal/tools/iq_pack.py) provide interface evidence. Synthetic tests check split metadata, tensor geometry, expert spans, dense index rows, pool allocation and shard offsets. They cannot establish numerical equivalence, real model fit, GPU execution or upstream build success. Python 3.12 helper tests use simulated package and converter commands; they neither install the container dependencies nor fetch sources.

## B4 — TabbyAPI and Radiance

The verified staged `manifest.json` SHA-256 values for `linux/amd64`, `gfx1201` are:

| Adapter | SHA-256 | Upstream evidence |
| --- | --- | --- |
| TabbyAPI v1.6.7 | `c2c67225eee563acf8fd9faa262cfe9f4342d6224f2f37ee203a95aa9a77798a` | [TabbyAPI](https://github.com/theroyallab/tabbyAPI/tree/8f92fac5d9307bf1e09668c3715b32ff46ad0333), [ExLlamaV3](https://github.com/turboderp-org/exllamav3/tree/8c593e4e5c88da76a4aaf8f1b1838bb7c1fce4e0), ROCm 10.2.0, PyTorch 2.15.0, Python 3.12 |
| Radiance v2.9.0 | `87963e2ce7dcef504d2fdbeb59883fdb08877bb4a3a0e097e2a8b5fbd65b4fc7` | [Radiance](https://codeberg.org/StillDeadcode/radiance/src/tag/v2.9.0), ROCm 10.1, `docker.io/stilldeadcode/radiance@sha256:e89e74c1905f7ec25c75a37af7921d4cc0859ee003ac391edb5cb974c5e6df13` |

TabbyAPI uses pinned source archives and a separate container dependency lock. EXL3 compatibility requires physical projections, dimensions, quantization evidence and tokenizer files. Synthetic tests use small tensors, not real weights. The [Radiance model pin](https://huggingface.co/StillDeadcode/qwen4-35b-a3b-iqr-v4/tree/d9d4be884da6da7b7b80cdc77fd3de6c38202bee) is `qwen4-35b-a3b-iq4r-v4-df2.rad`, 43,512,446,976 bytes, SHA-256 `22a77600f3848e6697bef8ca68754bc30a5f8e51a539c4a38ae07a61c35d2c43`. The card's streamed layers and projected resident weights are inputs to estimates, not a GPU measurement. Installed CPU fixtures substitute a small test pin in the test process only.

## B4 — Optional BetterBench

[BetterBench v26.12.1.1](https://github.com/GGZ14/BetterBench/releases/tag/v26.12.1.1), Apache-2.0, [revision `2e6e42a0d8257c3777d11a6e98a6697edad3d822`](https://github.com/GGZ14/BetterBench/tree/2e6e42a0d8257c3777d11a6e98a6697edad3d822), corpus 1.0, results schema 2. Release metadata shows no immutable release asset or signed tag. No matching PyPI release was found. Do not trust a version string, an installation script or an editable checkout. Build the pure wheel independently from that audited revision in an isolated build environment with reviewed build tools. The launcher accepts two local files only:

- `betterbench-26.12.1.1-py3-none-any.whl`: validate 25 package files against the pinned Git inventory. SHA-256 of the canonical sorted `[path, Git blob ID]` pairs: `f32b1ea0c61134a591eebcb32d542297b4840d191ac58080aeb3b2510500fd0a`. Check wheel metadata, entry point and RECORD separately. Review the SHA-256 of the actual operator-built archive.
- [`numpy-2.5.5-cp314-cp314-manylinux_2_27_x86_64.manylinux_2_28_x86_64.whl`](https://pypi.org/pypi/numpy/2.5.5/json), SHA-256 `c48960d420e90cf305cb1fde0d4e6082cc90512cda87a9acf0b6e04e91cf4abe`. This is the only runtime dependency, outside the host closure.

The installer uses a copied interpreter, no pip bootstrap, and pinned offline uv with no index or dependency resolution. It verifies installed bytes, version and CLI options before publication. The consumer invokes the CLI with update checks and HTML disabled. A private directory lock survives worker exit while the trusted single-process tool keeps the inherited descriptor. The file size limit applies per file, not as a disk quota. This requires private local Linux storage and cooperating processes under a trusted account.

The staging receipt binds the approved step, effect intent and directory identity in SQLite and on disk. Publication requires [Linux renameat2](https://man7.org/linux/man-pages/man2/rename.2.html) with `RENAME_NOREPLACE` through the local C library. No ordinary rename fallback is safe. Trusted direct installer commands inherit an exclusive lock on the registered state directory through `pass_fds`. Recovery requires that lock, including after cancellation.

The CPU gate uses synthetic wheels, controlled runners and native-format fixtures. It does not prove a real operator build, upstream runtime compatibility or an actual workload. Verify the wheel pair, stream options, usage, skipped depths, output files and telemetry on each authorized workstation. The launcher does not bundle BetterBench or import its modules.

## B6 — Offline launcher and visual evidence

The kit builder checks `requirements-runtime.txt` against the locked non-development export. Each of the nine pure runtime wheels must match its locked filename, size and SHA-256. Online assembly uses only pinned `files.pythonhosted.org` URLs without redirects. The source distribution, launcher wheel, requirements and wheels are bound to the authenticated `release.json` digest. No public index is an installation authority. See [installation and trust](../operator-guide.md).

The isolated CPU check uses CPython 3.14, a copied environment without pip, and uv 0.11.20 with offline, binary-only local inputs. It checks installed distribution contents, command parity, activation, startup and uninstall. Two-client upgrade and rollback tests use synthetic clients with real SQLite. The stage is not relocatable. Storage and version management require a trusted account, cooperating writers and Linux advisory locks. Cleanup also requires [statx](https://man7.org/linux/man-pages/man2/statx.2.html) birth time and live mount IDs.

Textual and Rich render [eight synthetic screens](../operator-guide.md#terminal-reference) without a browser dependency. The drift check normalizes generated identifiers and removes remote font rules. A separate visual check rendered the navigation graph with Mermaid 12.4.1 and inspected rasterized SVGs. Neither Mermaid nor a rasterizer is required by the installed launcher.

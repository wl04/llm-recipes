# Command and interaction contracts

`llm-recipes` and `python -m llm_recipes` use the same parser. `--help` lists available commands. Put global `--offline`, `--json` and `--data PATH` before a command. `paths` reports effective roots without initializing storage. The data path overrides `LLM_RECIPES_DATA`, then the `data` string in `settings.toml` under the XDG configuration root. A path is not an ownership receipt.

For a new store, `llm-recipes tui` offers interactive storage setup. `llm-recipes init --data PATH` saves the absolute path in `settings.toml` without prompting. `llm-recipes init` uses the effective roots without editing settings. The global `llm-recipes --data PATH init` override applies to that invocation only; repeat it on future commands unless the saved configuration resolves to the same path. Do not combine the two options. No form of `init` relocates a registered store. See [storage setup](operator-guide.md#choose-storage-before-initialization).

Run `llm-recipes tui` for the [interactive workspaces](ui/navigation.md). See the [action reference](ui/actions.md) for shortcuts, destinations and recovery paths.

Exit status: 0 success, 2 invalid input, 3 blocked or unavailable, 4 uncertain effect, 5 confirmed failure. JSON output is one object with `schema: 1` and either `result` or `error` (`reason`, `resource`, `detail`, `remedy`). Human diagnostics go to stderr. Help and version are plain text. Never include credentials in commands or request documents.

## Commands

Reviewed Jobs default to preview. To submit, repeat the same arguments with `--approve DIGEST --submission-id ID`. A lost response requires lookup by that ID, not a fresh submission. `--dry-run` never submits. Profile edits, projector pin registration, exports, store initialization and launcher management are direct commands, not Job previews.

`models import` can also present and approve the same plan in one interactive invocation. Non-interactive import requires an explicit approval digest and submission ID to change files.

| Intent | Syntax |
| --- | --- |
| Storage and inspection | `init [--data PATH]`, `doctor [--store \| --profile ID]`, `tui` |
| Models | `models list`, `models import PATH [PATH ...] [--dry-run]`, `models acquire MANIFEST.json`, `models pin-projector MANIFEST.json` |
| Runtimes | `runtimes list`, `runtimes install BUNDLE --digest SHA256`, `runtimes versions FAMILY`, `runtimes compare RELEASE`, `runtimes build RELEASE`, `runtimes provision RELEASE`, `runtimes verify RELEASE --installation ID --profile PROFILE` |
| Profiles | `profiles list`, `profiles devices`, `profiles show ID`, `profiles create`, `profiles edit ID --revision N`, `profiles duplicate ID --revision N --name NAME`, `profiles remove ID --revision N`, `profiles export ID --output FILE`, `profiles import FILE` |
| Lifecycle | `prepare PROFILE [--verify PROFILE ...]`, `start PROFILE [--dry-run]`, `instances list`, `logs INSTANCE [--limit N]`, `connect INSTANCE`, `stop INSTANCE` |
| Clients | `clients pi INSTANCE [--revision N]`, `endpoints list`, `endpoints release port:PORT --revision N`, `endpoints rebind port:PORT --revision N --profile ID --profile-revision N`, `endpoints reconcile port:PORT --revision N` |
| Verification | `verify INSTANCE [--streaming] [--images] [--tools]` |
| Monitoring | `monitor INSTANCE` |
| Benchmarking | `benchmark providers`, `benchmark install WHEEL_DIRECTORY`, `benchmark run INSTANCE_OR_PROFILE [--provider NAME] [--preset NAME] [--instance ID \| --temporary]` |
| Reports | `reports list`, `reports show REPORT`, `reports export REPORT --output NEW_DIRECTORY` |
| Jobs | `jobs list`, `jobs show ID`, `jobs submission KEY`, `jobs cancel ID --revision N`, `jobs resume ID [--revision N] [--foreground]`, `jobs reconcile ID`, `jobs retry ID [--revision N]` |
| Cleanup | `cleanup list CATEGORY`, `cleanup CATEGORY ID...` where CATEGORY is `history`, `forget`, `storage` or `installation` |
| Launcher | `launcher status`, `launcher install KIT --bin DIR --digest SHA256 --uv ABSOLUTE_UV [--current SHA256]`, `launcher rollback --current SHA256 --digest SHA256`, `launcher uninstall --current SHA256` |

IDs are stable resource keys, never display names. A new review is required for changed material facts. The UI dispatches the same request and submission ID. A row key includes immutable instance identity where applicable. Action IDs use `owner.verb`; action placement never authorizes execution. Tab and Shift+Tab traverse controls, arrows select, Enter activates the focused control, Escape returns, `?` opens Help, `r` refreshes, Ctrl+Q requests quit. Editors keep printable input. Returning restores the exact initiating selection or reports its loss.

`doctor --profile ID --json` adds checks for the saved selection to the host report. Inspect each finding's `reason`, `expected`, `observed`, `fresh` and `remedy` fields. A successful command means the report is available, not that every check passed. Missing resources, denied access, changed identities and port conflicts require different actions. Diagnosis neither prepares resources nor repairs them.

Use `doctor --store` for store compatibility without hardware or Docker probes. The `storage` field of the store finding identifies the status, supported schema range and observed schema when verified. When the store cannot be read safely, the observed schema is unknown. In the TUI, open **Ctrl+O → Diagnostics** with no inventory row selected for the same Store check.

`storage_paths` reports registered and effective data and database paths and the source of the effective data path. Missing, malformed and inaccessible registration evidence has no registered paths. A path mismatch does not establish whether the database exists or is readable. Restore the registered location or correct the override or saved setting before rechecking. Diagnosis does not change those paths.

## Local import and acquisition

Use `models import PATH [PATH ...] --dry-run` to plan a local import. Supply one folder or explicitly list one complete model set. If a folder contains several complete variants, select one with `--variant FINGERPRINT`. The plan lists the file mappings under the data directory’s `models/` library. The import never overwrites a destination.

In **Models** or the profile editor, open **Import model** (`Alt+I`). Enter paths and press Enter to inspect. Choose a variant only if prompted. Check the suggested name or edit it (`--display-name` in the CLI). When Copy is available, Enter on **Copy model** imports an independent copy and keeps the originals. Up and Down select a method without transferring files. Enter on the selected **Copy**, **Symlink** or **Hard link** performs the named action. On **Move**, Enter focuses **Move model**. Check the listed originals before confirming. **Details** (`s`) shows exact paths and space information.

A confirmed repeat shows the registered model name instead of transfer choices. Press Enter or Esc to edit the path. A destination conflict alone does not identify a duplicate. Follow progress in the importer or use **View job** (`j`). Back does not cancel work. Enter on **Done** returns to the refreshed inventory. From the originating profile draft, Enter on **Use this model** (also `u`) returns the exact imported variant without saving the draft or starting a service.

- **Move** (CLI default) renames each selected file on the same filesystem. The source names disappear. Use `--copy` or `--symlink` if the source and destination are on different filesystems.
- `--copy` keeps the originals, writes independent library files and checks source identity during the copy. Follow shard and byte progress in the terminal or in **Jobs**.
- `--symlink` requires the source paths to remain accessible. `--hard-link` requires the same filesystem and creates another name for the same inode. Neither creates an independent backup.

Copy and Hard link require access to `/proc/self/fd`. Copy also requires the library filesystem to support Linux anonymous temporary files (`O_TMPFILE`). Unsupported operations fail without switching transfer modes.

Ordinary GGUF imports use headers and file identity, not a checksum of the weights. A GGUF folder scan does not recurse, follow symbolic links, or read ordinary tensor payloads.

For a TabbyAPI import, supply the complete SafeTensors directory or explicitly list all weights and sidecars. Include the model config, tokenizer config and tokenizer. Use the shard index for split weights. The launcher hashes tokenizer sidecars for draft compatibility and limits each tokenizer sidecar to 64 MiB. It does not hash the weights.

Radiance RAD files and Strata BF16 projectors must match the adapter’s exact size and SHA-256 pins before transfer. For a Strata MTP draft, include both inventory records and every listed tensor. The importer accepts the tensors next to the records or in their `tensors/` subdirectory. It verifies the inventory and tensor digests and preserves their basenames in the library. The Strata conversion checks the image’s own tensor pins.

For a Hugging Face cache snapshot, provide the path under `snapshots/<commit>` rather than a moving reference. Only **Copy** and **Symlink** are available. The importer preserves the snapshot filenames and validates links to regular blobs in that cache. **Symlink** points directly to those blobs, so keep the blobs available. Import does not move or hard-link cache files.

Import from outside the managed data directory. Forgetting a catalog reference does not remove a library entry or delete external files. A successful import or a path under `models/` is not a physical removal receipt. Model details show recorded external link targets; the retained Job records the transfer method and its effects.

The terminal prints the Job ID when the import is admitted. Interrupting the progress display does not cancel the Job. If execution was interrupted, use `jobs show ID` to inspect the source, destination and step receipts. `jobs reconcile ID` confirms the interrupted effect without moving the remaining files. When reconciliation confirms the outcome and the remaining files are unchanged, use `jobs resume ID` to continue the same import. If a step remains uncertain, preserve its source, destination and any reported quarantine path. Do not rerun the command against a partially moved folder.

If a Move stops before it records its quarantine receipt, or a transfer changes file metadata before it records its publication receipt, reconciliation may leave the Job uncertain. A matching filename, size or inode does not prove that the approved file is unchanged.

For `models acquire MANIFEST.json`, supply an independently verified set of public HTTPS files. Each name is a single filename, not a relative path. Each size is an exact byte count. Supply the SHA-256 of the file body, not an ETag. This example illustrates the schema; it is not a downloadable model:

```json
{"schema":1,"files":[{"name":"weights.gguf","url":"https://example.invalid/revision/weights.gguf","size":240,"sha256":"bf22fbc05de8d23a452f4192614be1066c1f5964f92dd0a9da29f97ee416f486"}]}
```

Do not include secrets in paths or URLs. Redirects, credentials, query strings and unpinned repository downloads are unsupported. `--offline` blocks missing transfers but permits verified local reuse. The launcher does not treat equal content as proof of ownership. If publication stops between filesystem and database writes, inspect the Job and use **Reconcile**. A confirmed intermediate result does not authorize the remaining steps. Cancel blocked work and review a new operation to reuse verified bytes.

For Strata vision, `models pin-projector MANIFEST.json` saves one `.gguf` entry in this format and returns its pin ID. In **Models**, press `w`, inspect the manifest, then choose **Save projector pin** (`Ctrl+K`). `Ctrl+D` instead reviews a separate model download. Saving a pin records public metadata only. It does not fetch bytes, create a Job, select a profile or establish compatibility. Keep the ID; the launcher does not need the original manifest to prepare the profile.

Strata vision requires the pinned BF16 CLIP projector of **907543008 bytes**, SHA-256 `b1a82259702816a5330d7bd7607cd9676b11780e79ff7348c21103ff3ce49bd0`. Verify the source independently. The launcher checks the complete file and GGUF metadata before conversion. A filename is not evidence of compatibility.

Managed downloads require a private local filesystem with hard links, advisory locks and Linux `user.*` extended attributes. The launcher binds each partial to its store, device, inode, expected hash and size. A replaced or unmarked partial blocks reuse. Inspect the storage; do not delete or rename files that have an active or uncertain writer.

## Runtime registration and provisioning

`runtimes install BUNDLE --digest SHA256` is the advanced import command for a separately staged directory and a trusted SHA-256 of its exact `manifest.json` bytes. This command verifies and materializes a bundle. It does not build an image, pull a base, execute helpers, switch a profile or start a service. The bundle digest is distinct from the review digest, registry digest and daemon-local image ID.

Use `runtimes list` to find the exact starter release ID. Use `runtimes versions FAMILY` for the manifest digest and registration evidence. Review and approve a build without a model:

```sh
llm-recipes runtimes build "$RELEASE" --dry-run
llm-recipes runtimes build "$RELEASE" --approve "$REVIEW_DIGEST" --submission-id "$SUBMISSION_ID"
```

Check the pinned base, required transfers and build mode in the review. Copy the review digest, not the manifest digest. The build registers its exact packaged bundle when needed. Use `--offline` for a local-only review. A missing input requires a new decision, not a different release. There is no trusted latest feed or prebuilt final image source.

For a registered release, `runtimes compare RELEASE` shows the hypothetical effect of switching profiles, without saving changes.

If comparison requires foreground Docker access, the CLI returns `interactive-required` without prompting. In **Runtimes → More → Advanced runtime actions…**, use **Authenticate and inspect** (`a`) to retry only the selected comparison. Authentication does not approve any work.

`runtimes provision RELEASE [--strategy automatic|build|prebuilt]` reviews an image independently of models. Automatic can reuse a verified local installation or plan a local build. Prebuilt is blocked, not a fallback to Build. Add `--verify PROFILE` once for each temporary verification target. To verify an existing image without rebuilding, use `runtimes verify RELEASE --installation ID --profile PROFILE` and repeat `--profile` as needed. The release, profile revisions and installation must match. These commands do not change a profile's pin.

To stage Strata from the launcher source distribution, set `STRATA_SOURCE` to the physical path of `src/llm_recipes/runtime_contexts/strata`. Use the Python interpreter that has the matching launcher installed:

```sh
bundle=$(mktemp -d)
python -I -c 'from llm_recipes.adapters.strata import stage; from pathlib import Path; import sys; print(stage(Path(sys.argv[1]), Path(sys.argv[2])).sha256)' "$STRATA_SOURCE" "$bundle"
```

Compare the output with the trusted release digest, not a digest supplied by an untrusted folder. See the [reference bundle evidence](research/dependencies.md#strata). Preview `llm-recipes runtimes install "$bundle" --digest "$TRUSTED_SHA256"`. After the Job succeeds the managed copy is independent of the staging folder. A fresh approval is required if Docker access changes between review and execution, including for Stop. A verified installed image can remain usable when a build-only base is no longer present.

For TabbyAPI or Radiance, use the corresponding `llm_recipes.adapters.tabbyapi` or `llm_recipes.adapters.radiance` stage function and the matching audited directory. The supported bundles target Linux x86-64 and one `gfx1201` GPU. Review provisioning costs separately from model memory estimates.

- **TabbyAPI with ExLlamaV3** serves a supported dense Qwen3 or Llama text model with verified ExLlamaV3 (EXL3) tensors. Use `context` in multiples of 256 (1024–131072, default 4096, limited by the model) and `cache_bits` of 4, 6 or 8. To enable drafting, select the `draft` asset and set `draft` to true. A native draft shares the tokenizer and vocabulary; an unquantized compatible draft requires a separately visible GPU conversion in Prepare. `draft_bits` accepts 3, 4, 5, 6 or 8 and does not change a native draft. Unsupported layouts, incomplete shards and vision are blocked.
- **Radiance** accepts only the [pinned RAD artifact](research/dependencies.md#tabbyapi-and-radiance), not any file with a matching name. Text only, one slot, i8 KV cache, no draft or vision. Use a lowercase served ID with digits, hyphen or underscore. `context` is a multiple of 256 from 1024 to 266240 (default). A projection is not a measured fit.

## Local profiles

Use `models list` for variant IDs, `runtimes list` for release IDs and `profiles devices` for GPU claims. A runtime family is not a release. Use an API model ID, not a display label. For example:

```sh
llm-recipes profiles create --name Local --model "$VARIANT" --release "$RELEASE" \
  --device "$DEVICE" --port 5190 --served-id local-api --settings '{"context":8192}'
```

For Strata vision, use `--assets '{"projector":"VARIANT_ID"}'` with a registered variant or replace `VARIANT_ID` with the exact ID from `models pin-projector`. Include `"vision":true` in `--settings`. Portable export includes the required size and hash, not the URL or local pin. Import matches registered variants and never selects a download source. `--installation ID` pins an existing installation. `profiles edit` accepts the same fields. Omit a field to keep it. Each supplied JSON object replaces that entire mapping. Specify `--installation ''` to clear a pin. Use the current revision for edits, duplication and removal. These commands change references only. They do not prepare resources or change a running instance.

The CLI exports to a new file only. Portable export requires checksum-pinned model files; a local GGUF import without a checksum can still be used in a local profile. Import checks portable requirements and returns a draft or blockers without saving, downloading or starting anything. Inspect the matched local IDs and use `profiles create` to save a new profile.

### Profiles in the terminal

1. Choose **Create a profile** or press `n`. Enter a name. Use `o` on **Profiles** to import a portable document instead.
2. Choose a model (`F2`) and an exact runtime release (`F3`). Use `Alt+I` to import a local model. You can use a registered release without building it. If you build a missing release, wait for the result. Choose **Use this model** or **Use this runtime** to return the selection to the draft. Choose a device (`F4`) if prompted.
3. Check optional settings under **More**. Use `F5` for runtime settings. `F6` applies Compact where supported and preserves explicit overrides. For supported releases, `F7` selects a projector variant or source pin, `F8` selects MTP and `F9` selects a draft. Enable the corresponding setting separately. **Compare variants** can read large files. Choosing a different model requires an explicit selection.
4. **Save** (`Ctrl+S`) selects the saved revision. It does not prepare or start it. Check the decision beside the selection. **Prepare** (`p`) approves the displayed missing work. **Start** (`g`) separately approves a launch and rechecks the revision, device and endpoint. Follow progress in place. Use **Connect** for the matching ready service. If Start is uncertain, use **Check outcome** instead of starting again. Startup does not verify inference.
5. Use `x` to export the selected revision. Supply an absolute path and press `Ctrl+S`. For an existing portable document, check the destination and choose **Replace file** separately. Back preserves the file. The launcher refuses unknown content, linked files, unsafe permissions, registered artifacts and protected storage. Do not edit the destination concurrently. The final filesystem rename assumes cooperating writers. If publication is uncertain, inspect the file and any private stage before proceeding.

Use `Ctrl+P` for read-only Help, including inside a text field. Use `Ctrl+O` for More where offered. See the [action reference](ui/actions.md) and [navigation diagram](ui/navigation.md).

## Preparation and retry

`prepare PROFILE` previews the prerequisites of one exact profile revision. `--verify PROFILE` adds one temporary verification target. Repeat the option for additional targets on the same image. Preparation alone does not start a server or run tests. `runtimes build RELEASE` is a separate build-only request with its own approval. These operations require a registered engine provider; the launcher refuses unsupported targets rather than choosing another engine.

With vision enabled, review the exact projector source, byte count and hash, image build and conversions together. The projector conversion requires both verified bytes and the approved image. A partial file counts toward occupied disk space, not verified content. The transfer budget allows for the full file. If the source is missing offline, disable vision explicitly or make the exact bytes available before approval. Start never acquires missing assets.

Compare transfer bytes, peak disk, additional space beyond existing partials, and the per-device memory estimate. An unknown value is not zero. A predicted overrun is a warning; missing critical evidence blocks approval. Review each step's inputs, access and reuse policy. A verified cache hit can make a new review a no-op. No-op and blocked reviews cannot be submitted.

For conversion and temporary verification, inspect **Details** or the `resources` review fact. Check each host source, container path and access mode. The `{intent}` segment denotes the private output directory for the named conversion slot, not a user-supplied path. A consumer can use that slot only after verification. `/tmp` is private writable memory-backed storage. A conversion also writes to `/output`; the model and runtime inputs are read-only.

The CLI reconstructs the preview from the current inputs. If a different writer has already completed a reusable step, run the preview again and approve its new digest. An open TUI review retains the original plan and can accept the exact verified output when that plan explicitly permits reuse.

In **Profiles**, inspect the displayed work before pressing Enter on **Prepare**. Use **Details** (`i`) for the full plan. If material facts change, use **Review changes** and decide again. **Check submission** looks up an unanswered request without creating work. **History cleared** confirms earlier admission and disposition even though the detail is gone. **View job** (`j`) is optional during progress.

Open **Runtimes** or choose **Build a runtime** from an empty library. Each row identifies one release. Highlight it with the arrows or a click. Press `/` to filter; Enter in the filter returns to the list without submitting. Check the download, disk estimate and Docker access in **Build requirements**, to the right of the list at 120 columns or more and below it on narrower terminals. If Docker inspection requires a grant, **Enter Review build** opens the system prompt and retrieves the exact plan. **Details** (`s`) shows the bundle, pinned base and build flags. A verified reusable installation needs no build.

- **Download** estimates the compressed layers still needed for a pinned base. **Details** separates the full layer size from the estimated remaining bytes. Docker may reuse more layers. Package downloads during the build are separate and can be unknown. A cached base alone does not make a network build offline-ready.
- **Disk space** compares a generic peak allowance with current free space. Actual use can be higher. Shared storage counts once. For separate Docker and containerd filesystems, check both: the split is unknown. **Below allowance** warns of a possible shortfall; it does not block approval. If a storage path cannot be verified or read, check it on the Docker host. Press `r` to refresh the observations.

With the release list focused, **Enter Build <version>** approves the visible plan once. If the plan changes, inspect **View changes** and decide again. If the response is lost, use **Check submission** (`k`) to resolve the original attempt. This build requires no model or profile. It does not run inference tests, start a model or replace a blocked preparation.

Progress and the result appear in the same pane as the requirements. Changing tabs does not cancel work. Keep the launcher open for a session build. For an eligible job, **More → Cancel job…** opens a confirmation on **Keep running**. A request does not confirm a stop or undo completed steps. **View job** (`j`) is optional. After success, use **View installation** (`i`) to inspect the image for this receipt, or **Refresh** (`r`) to inspect current requirements.

A **Failed** build can identify a Dockerfile command that exited with an error, such as the Strata vision CMake step. The launcher checks that the original daemon has no image for this operation. It does not save raw build output.

If the outcome is **uncertain**, do not submit another build. Check **View job** (`j`) or `jobs show ID`. For a Buildx state error, check the system Buildx plugin and writable space in `/tmp` (direct) or `/run` (privileged). Do not grant users write access to `/run`.

Restore access to the original daemon, then use **Reconcile** or `jobs reconcile ID`. This checks all images, including untagged results, without rebuilding. It accepts only one image with the expected platform, bundle and operation labels. If no image matches, the launcher checks up to eight recent failed Buildx records for a completed command failure with both exact labels. Missing images alone do not prove failure. If the evidence is unavailable or inconclusive, read **Last check** and keep the job ID and diagnostic for investigation. Do not prune or retag the image.

Use `jobs retry ID --revision N` or **Jobs → Review failed…** for a confirmed failure. Review the recalculated costs and submit separately. Retry does not run the remaining unstarted steps. An offline retry can use completed, verified inputs but cannot repeat a failed download. If a failed producer or a required input changed, review the full operation instead. The launcher retains the parent detail while an admitted retry needs it.

## Running services and client bindings

Review `start PROFILE --dry-run` after preparation. Check the image, mounts, arguments, device and loopback port. A bridge permits outbound traffic. A copied Docker command bypasses managed protections. Check the admitted Job and `instances list` for the exact instance ID. **Ready** means the service advertised the expected model. `verify INSTANCE` separately tests inference with an exclusive consumer lease. Request only supported extra checks. It does not measure speed or stop the borrowed instance.

Use `connect INSTANCE` for live identity-checked discovery and curl and Python examples. `logs INSTANCE` reads a bounded tail. The launcher hides sensitive lines and ambiguous structured fragments because a tail can start mid-record. Do not send credentials to a runtime or share unreviewed logs. In **Instances**, Enter opens Logs; Back returns without stopping. A reviewed `stop INSTANCE` acts on the original launch even after a profile edit. Do not retry an uncertain start: reconcile its Job.

[Pi setup](clients/pi.md#connect-pi-to-a-local-model) is optional. `clients pi INSTANCE` reviews a separate change to `~/.pi/agent/models.json` under the account home. The parent directory must be private. Do not run concurrent unmanaged editors. Existing unrelated providers are preserved. A private backup can contain secrets. Protect it as carefully as the original. The stable provider key is `llm-recipes-PORT`.

A managed reservation survives Stop. Inspect `endpoints list` for the current revision. Release removes the managed provider before freeing the port. Rebind requires a different prepared service on the same port and an explicit review. Reconcile an interrupted edit before reusing the port. These reservations constrain the launcher, not unrelated host processes. Recheck live identity before use.

`monitor INSTANCE` reads one host-wide CPU, memory and selected GPU sample for a running instance. It does not run inference or need BetterBench. CPU ticks are cumulative; compare two samples for a rate. Missing readings are null with a reason, not zero. The readings are not per-container usage.

## Optional benchmarks and reports

`benchmark providers` lists presets, not installed tools. Verification and serving do not need BetterBench. Use an independently audited build of the [exact pinned wheel pair](research/dependencies.md#optional-betterbench) in a physical directory. Use ordinary user-owned files with no links or group/other write access. Use CPython 3.14 on Linux x86-64 and `/usr/bin/uv` 0.11.20. Preview `llm-recipes --offline benchmark install /absolute/wheels`, check the digests and interpreter, then approve that installation Job separately. Installation does not run a workload. Do not install these wheels into the launcher environment.

Use privately owned physical state and data directories with mode `0700`. The installer probes a private stage, then publishes it without replacing an existing directory. This requires Linux `renameat2(RENAME_NOREPLACE)` support. After an interruption, leave `.betterbench-*.stage` and `.betterbench-*.intent` in the data directory. Reconcile the Job before another attempt. An installer process can still own the state lock after worker exit. Do not move the evidence to clear a reservation.

Choose **one** target, then preview and approve the workload with its own submission ID:

```sh
llm-recipes benchmark run INSTANCE
llm-recipes benchmark run PROFILE --instance INSTANCE
llm-recipes benchmark run PROFILE --temporary --preset full
```

A borrowed instance stays running. Verify, another benchmark, Stop, rebind and release are blocked during its lease. `--temporary` includes an explicit GPU launch and teardown, not preparation. Review access, exact model, context, private output, telemetry and load. A temporary launch does not create a persistent instance. The launcher checks streaming with usage before dispatch. It does not accept a free-form endpoint. Cancel via Jobs. If exit or teardown is uncertain, restore access and reconcile the Job. Do not repeat the load to recover evidence.

BetterBench defaults to **quick**: decode only, eight categories, one warmup and five measured passes each. **full** requests three warmups and 20 passes each, prefill at 2000, 8000, 16000, 32000 and 64000 tokens (two warmups and eight measured passes per depth), and 48 requests at each concurrency of 1, 2, 4 and 8. Depths require 272 additional tokens of headroom. Skipped or missing measurements leave incomplete evidence. Estimated throughput is not measured usage. No benchmark result proves readiness.

`reports list` shows catalog entries. `reports show REPORT` verifies the files before returning the normalized result. `identity.measurement_started_unix_ns` records the start of the measurement attempt in nanoseconds since the Unix epoch. Use `reports export REPORT --output /private/new-directory` to copy sensitive native evidence, not to open HTML. Export never overwrites a directory. An interrupted export may leave a partial directory. Host-wide telemetry is optional and is not per-process usage. Storage allows 32 attempt directories including incomplete attempts. Each allows up to 16 MiB each of JSON and optional HTML, 8 MiB of telemetry, a 128 KiB summary and a 1 KiB execution record. Clearing a Job does not remove its report.

### Performance in the terminal

In **Instances**, use `z` for Monitor or `h` for a separate functional Verify review. Use `k` on an eligible instance or saved profile for Benchmark. Select the provider and preset. On a profile, explicitly choose an idle matching service or a temporary GPU start with teardown. To install a missing tool, enter the local wheel directory and use `Ctrl+T` for a separate review. To review the workload, use `Ctrl+S`. Check the target, load and lifetime before choosing **Run benchmark**.

Open **View job** and use `t` for that Job's result when a report is available. From **Jobs**, `Ctrl+T` opens Results and `F2` chooses a report. Check the completed phases, sample quality, units and warnings before comparing results. Enter a new absolute directory and press `Ctrl+S` to export. A changed receipt requires a fresh selection.

## Cleanup and retention

In **Jobs**, use `Ctrl+G` for Manage. Choose one category, select up to 32 exact items and use `Ctrl+S` for review. Check the count, IDs, references, protected items and reclaimable bytes. Unknown space is not zero. Export needed reports first. **Remove selected items** is irreversible. Back does not submit. A changed selection or reference requires a new decision.

| Category | What removal does | What it keeps |
| --- | --- | --- |
| `history` | Clear selected completed Job details | Submission receipts, resources, reports and their ownership evidence |
| `forget` | Retire eligible catalog records without removing bytes | External files and separately registered resources |
| `storage` | Remove verified, owned blobs, bundles, conversions or report trees | External files and other physical objects |
| `installation` | Remove an eligible, untagged managed image by immutable ID without forcing or pruning parents | Runtime bundle and models |

For example, use `llm-recipes cleanup list history` and `llm-recipes cleanup history "$JOB_ID"` to inspect a preview. Approve only the exact digest with a new submission ID. Remove a profile separately with `profiles remove ID --revision N`. Use [launcher uninstall](operator-guide.md#upgrade-rollback-and-uninstall) only for the managed command. No option cascades into model deletion.

The launcher retains up to 512 completed Job details plus parents needed for active retries. Receipts survive automatic and manual clearing. A cleared key confirms admission and disposition, but cannot restore details or authorize another execution. Reports have their own count and size limits; there is no automatic report eviction.

Finish or reconcile active work before cleanup. References, leases, stopped containers, unknown Docker state, path changes or insufficient ownership evidence can block removal. Reusing a directory does not grant ownership. Physical file cleanup needs Linux `statx` birth time and mount IDs plus no-replace rename support. Keep other writers away from managed storage. An interrupted batch can remove some items and retain others. Reconcile its Job; recovery cannot start an undispatched item. Do not manually remove quarantine entries or reset claims. Review any remaining items separately.

## Recover an interrupted submission

The Jobs list includes all active Jobs and the 100 most recently completed Jobs. Use `jobs show ID` for older retained details. In Profiles, each saved revision included in a combined preparation links to the same active Job.

After approval, the review shows progress for that submission. **View job** opens details only while the matching Job is retained. **Back** returns to the same progress view, then to the initiating workspace or draft without stopping work.

In the terminal, open **Jobs → Needs attention** and choose **Check submission**. Checking cannot approve, resume or retry work. Open a Job only after the launcher confirms the exact receipt. If history is cleared, the original Job ID and outcome remain visible. **Dismiss result** removes the verified submission from Needs attention; it does not cancel the Job. If nothing was admitted, return to the same review to decide again. Use **Abandon absent attempt** only to discard that correlation and start a different review.

If another terminal dismisses a handle, check the original receipt again. When there is no matching receipt and the handle is no longer current, refresh the review before making a new decision.

Use **Search retained history** to find older Jobs by operation, target, state or Job ID. **Find CLI receipt…** checks a key in the current store. No receipt in this store does not establish what happened in another store.

For CLI submissions:

1. Inspect the preview. For example, run `llm-recipes --offline --json models import /absolute/path/to/model.gguf --dry-run`.
2. To approve, replace `--dry-run` with `--approve DIGEST --submission-id KEY`. Use the preview digest and a fresh key for this operation. Admission does not mean execution succeeded.
3. If the response is lost, run `llm-recipes --json jobs submission KEY`. Keep the same key and digest. Do not resubmit if the store cannot confirm absence.
4. Use `jobs show ID` or open the Job from the Jobs tab. `jobs resume ID` rechecks an eligible unclaimed operation. It cannot restart an uncertain effect. `jobs retry ID` previews only confirmed failures. `jobs reconcile ID` checks external evidence and can complete an interrupted publication. Cancelling a Job never deletes the registered source.

If a detached worker cannot use a terminal-scoped Docker grant, check `jobs show ID`. For a queued Job, run `jobs resume ID --revision N --foreground` in the authorized terminal. Keep it open until the worker returns. This uses the same approval, worker lock and conditional claim. It neither prompts for credentials nor repeats an uncertain effect.

In **Runtimes**, the launcher selects the execution session for the approved build. A Docker grant tied to the terminal uses the launcher session. A detached worker's explicit authentication refusal can also trigger continuation of that same queued job. A queue delay alone never requests a password. Do not submit a second build to resolve a delay.

For manual recovery in **Jobs**, **Check session access** (`k`) checks the approval and Docker access without claiming or starting an eligible job. **Resume queued job** (`u`) requests another detached worker.

If the check requires a grant, use **Authenticate Docker** (`g`). The OS handles authentication; the launcher then rechecks the same Job. After a successful check, choose **Run in this session** (`x`) to use the same approval and claim in the launcher's terminal. **Authenticate and inspect** repeats only a read. A denied or cancelled challenge does not run work. Use **Check session access** to check again without prompting.

**Back** closes the Job view without stopping the worker. **Quit** leaves detached work running but is unavailable while an in-session worker is active. **Cancel job** requests cancellation. A running Docker command can continue until it returns or times out. Wait for confirmed termination. Reconcile uncertain effects before considering a retry.

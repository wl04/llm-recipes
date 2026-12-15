# Command and interaction contracts

`llm-recipes` and `python -m llm_recipes` use the same parser. `--help` lists available commands. Put global `--offline`, `--json` and `--data PATH` before a command. `paths` reports effective roots without initializing storage. The data path overrides `LLM_RECIPES_DATA`, then the `data` string in `settings.toml` under the XDG configuration root. A path is not an ownership receipt.

Run `llm-recipes tui` for the [interactive workspaces](ui/navigation.md). See the [action reference](ui/actions.md) for shortcuts, destinations and recovery paths.

Exit status: 0 success, 2 invalid input, 3 blocked or unavailable, 4 uncertain effect, 5 confirmed failure. JSON output is one object with `schema: 1` and either `result` or `error` (`reason`, `resource`, `detail`, `remedy`). Human diagnostics go to stderr. Help and version are plain text. Never include credentials in commands or request documents.

## Integration vocabulary

The following contracts govern the implementation lanes. Commands appear in help only when wired. Long operations default to preview. Submit the same arguments with `--approve DIGEST --submission-id ID`. A lost response requires lookup by that ID, not a fresh submission. `--dry-run` never submits.

| Intent | Syntax |
| --- | --- |
| Storage and inspection | `init`, `doctor [--profile ID]`, `tui` |
| Models | `models list`, `models add PATH`, `models acquire MANIFEST.json` |
| Runtimes | `runtimes list`, `runtimes install BUNDLE --digest SHA256`, `runtimes build RELEASE` |
| Profiles | `profiles create NAME --model ID --runtime ID`, `profiles export ID --output FILE`, `profiles import FILE` |
| Lifecycle | `prepare PROFILE [--verify PROFILE ...]`, `start PROFILE [--dry-run]`, `instances logs ID`, `instances stop ID` |
| Evidence | `verify INSTANCE`, `benchmark INSTANCE [--preset NAME]` |
| Jobs | `jobs list`, `jobs show ID`, `jobs submission KEY`, `jobs cancel ID --revision N`, `jobs resume ID`, `jobs reconcile ID`, `jobs retry ID [--revision N]` |

IDs are stable resource keys, never display names. A new review is required for changed material facts. The UI dispatches the same request and submission ID. A row key includes immutable instance identity where applicable. Action IDs use `owner.verb`; action placement never authorizes execution. Tab and Shift+Tab traverse controls, arrows select, Enter activates the focused default, Escape returns, `?` opens Help, `r` refreshes, Ctrl+Q requests quit. Editors keep printable input. Returning restores the exact initiating selection or reports its loss.

## Local registration and acquisition

Use `models add PATH` for a local file or directory. Check the candidate formats, architectures, quantization, missing shards and duplicate bytes. The operation registers external references. Keep the original files available. A pinned Hugging Face snapshot may reference its adjacent blob directory. Do not pass a moving branch name.

For `models acquire MANIFEST.json`, supply an independently verified set of public HTTPS files. Each name is a single filename, not a relative path. Each size is an exact byte count. Supply the SHA-256 of the file body, not an ETag. This example illustrates the schema; it is not a downloadable model:

```json
{"schema":1,"files":[{"name":"weights.gguf","url":"https://example.invalid/revision/weights.gguf","size":240,"sha256":"bf22fbc05de8d23a452f4192614be1066c1f5964f92dd0a9da29f97ee416f486"}]}
```

Do not include secrets in paths or URLs. Redirects, credentials, query strings and unpinned repository downloads are unsupported. `--offline` blocks missing transfers but permits verified local reuse. The launcher does not treat equal content as proof of ownership. If publication stops between filesystem and database writes, inspect the Job and use **Reconcile**. A confirmed intermediate result does not authorize the remaining steps. Cancel blocked work and review a new operation to reuse verified bytes.

Managed downloads require a private local filesystem with hard links, advisory locks and Linux `user.*` extended attributes. The launcher binds each partial to its store, device, inode, expected hash and size. A replaced or unmarked partial blocks reuse. External registration rejects marked downloads, including incomplete transfers and aliases. Inspect the storage; do not delete or rename files that have an active or uncertain writer.

`runtimes install BUNDLE --digest SHA256` accepts a separately staged directory and a trusted SHA-256 of its exact `manifest.json` bytes. This command verifies and materializes a bundle. It does not build an image, pull a base, execute helpers, switch a profile or start a service. The bundle digest is distinct from the review digest, registry digest and daemon-local image ID.

## Preparation and retry

`prepare PROFILE` previews the prerequisites of one exact profile revision. `--verify PROFILE` adds one temporary verification target. Repeat the option for additional targets on the same image. Preparation alone does not start a server or run tests. `runtimes build RELEASE` is a separate build-only request with its own approval. These operations require a registered engine provider; the launcher refuses unsupported targets rather than choosing another engine.

Compare transfer bytes, peak disk, additional space beyond existing partials, and the per-device memory estimate. An unknown value is not zero. A predicted overrun is a warning; missing critical evidence blocks approval. Review each step's inputs, access and reuse policy. A verified cache hit can make a new review a no-op. No-op and blocked reviews cannot be submitted.

The CLI reconstructs the preview from the current inputs. If a different writer has already completed a reusable step, run the preview again and approve its new digest. An open TUI review retains the original plan and can accept the exact verified output when that plan explicitly permits reuse.

In **Profiles**, select a preparable row and press `p`. Use **Resources & details** to inspect the plan. **Approve preparation** submits exactly that review. If material facts change, use **View changes** and make a new decision. **Check submission** looks up an unanswered submission without creating work. Keep the displayed submission ID for lookup if you leave the application. **History cleared** confirms earlier admission and disposition even though the detail is gone.

In **Runtimes**, select a family and press `b` for **Build only**. Choose an exact release, inspect the build steps, then select **Approve build only**. This operation does not require a profile or a model. Build only is never a fallback for a blocked preparation.

Use `jobs retry ID --revision N` or **Jobs → Review failed…** for a confirmed failure. Review the recalculated costs and submit separately. Retry does not run the remaining unstarted steps. If a failed producer or a required input changed, review the full operation instead. The launcher retains the parent detail while an admitted retry needs it.

## Recover an interrupted submission

1. Inspect the preview. For example, run `llm-recipes --offline --json models add /absolute/path/to/model`.
2. To approve, repeat the same command with `--approve DIGEST --submission-id KEY`. Use the preview digest and a fresh key for this operation. Admission does not mean execution succeeded.
3. If the response is lost, run `llm-recipes --json jobs submission KEY`. Keep the same key and digest. Do not resubmit if the store cannot confirm absence.
4. Use `jobs show ID` or open the Job from the Jobs tab. `jobs resume ID` rechecks an eligible unclaimed operation. It cannot restart an uncertain effect. `jobs retry ID` previews only confirmed failures. `jobs reconcile ID` checks external evidence and can complete an interrupted publication. Cancelling a Job never deletes the registered source.

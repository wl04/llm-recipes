# Command and interaction contracts

`llm-recipes` and `python -m llm_recipes` use the same parser. `--help` lists available commands. Put global `--offline`, `--json` and `--data PATH` before a command. `paths` reports effective roots without initializing storage. The data path overrides `LLM_RECIPES_DATA`, then the `data` string in `settings.toml` under the XDG configuration root. A path is not an ownership receipt.

Run `llm-recipes tui` for the [interactive workspaces](ui/navigation.md). See the [action reference](ui/actions.md) for shortcuts, destinations and recovery paths.

Exit status: 0 success, 2 invalid input, 3 blocked or unavailable, 4 uncertain effect, 5 confirmed failure. JSON output is one object with `schema: 1` and either `result` or `error` (`reason`, `resource`, `detail`, `remedy`). Human diagnostics go to stderr. Help and version are plain text. Never include credentials in commands or request documents.

## Integration vocabulary

The following contracts govern the implementation lanes. Commands appear in help only when wired. Long operations default to preview. Submit the same arguments with `--approve DIGEST --submission-id ID`. A lost response requires lookup by that ID, not a fresh submission. `--dry-run` never submits.

| Intent | Syntax |
| --- | --- |
| Storage and inspection | `init`, `doctor [--profile ID]`, `tui` |
| Models | `models add PATH`, `models acquire ID` |
| Runtimes | `runtimes install BUNDLE --digest SHA256 [--strategy auto\|prebuilt\|build]` |
| Profiles | `profiles create NAME --model ID --runtime ID`, `profiles export ID --output FILE`, `profiles import FILE` |
| Lifecycle | `prepare PROFILE`, `start PROFILE [--dry-run]`, `instances logs ID`, `instances stop ID` |
| Evidence | `verify INSTANCE`, `benchmark INSTANCE [--preset NAME]` |
| Jobs | `jobs show ID`, `jobs submission KEY`, `jobs cancel ID --revision N`, `jobs resume ID`, `jobs reconcile ID` |

IDs are stable resource keys, never display names. A new review is required for changed material facts. The UI dispatches the same request and submission ID. A row key includes immutable instance identity where applicable. Action IDs use `owner.verb`; action placement never authorizes execution. Tab and Shift+Tab traverse controls, arrows select, Enter activates the focused default, Escape returns, `?` opens Help, `r` refreshes, Ctrl+Q requests quit. Editors keep printable input. Returning restores the exact initiating selection or reports its loss.

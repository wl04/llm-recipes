# Operator guide

Use a dedicated Linux account for first evaluation. The launcher has one authority per account. It does not migrate old data or adopt existing installations. No hosted launcher kit, signed update feed or prebuilt final image is required.

## Install from audited sources

Use a trusted CPython 3.14 installation at a stable path without spaces, uv 0.11.20, and private local storage. Runtime builds and serving also require the default local Docker socket, `/usr/bin/docker`, supported ROCm devices and sufficient disk space. Use Docker Engine 28 or later for serving. Do not run the launcher as root. An installation does not need Docker access.

From a trusted source tree, build in a new private directory. Set `WHEELHOUSE` to an absolute directory containing the nine locked runtime wheels. Instead of `--wheelhouse "$WHEELHOUSE"`, use `--fetch` to permit the builder to fetch only those pinned wheels. `uv sync` and `uv build` can also need network access for their own locked or pinned inputs.

```bash
set -eu
umask 077
work=$(mktemp -d)
export UV_PROJECT_ENVIRONMENT="$work/bootstrap"
uv sync --locked --python 3.14 --no-dev --no-editable
uv build --out-dir "$work/dist"
bootstrap="$work/bootstrap/bin/llm-recipes"
kit="$work/kit"
"$work/bootstrap/bin/python" scripts/build_release.py --dist "$work/dist" \
  --output "$kit" --wheelhouse "$WHEELHOUSE"
```

The printed value is the SHA-256 of the exact `release.json` bytes. Record it as `TRUSTED_DIGEST` at the trusted build location. If another administrator provides a kit, obtain this digest over a separate authenticated channel and use an independently trusted bootstrap. **Do not execute a wheel or installer from an unverified kit to verify itself.** A checksum delivered with the same download is insufficient. Keep the kit as a flat directory, without extra files or links. Git and the source tree are not needed on the target once you have a trusted bootstrap and kit.

### Choose storage before initialization

Run `"$bootstrap" paths` to inspect the XDG roots. The database is `launcher.sqlite3` under state. Managed models, runtime bundles, conversions, the optional benchmark installation and reports use data. Configuration, state and cache stay in their standard locations.

Choose **one** setup method:

- Run `"$bootstrap" tui` for a new store. Check the proposed path, filesystem and free space. These describe the nearest existing directory, not a reservation. Verify that the intended drive is mounted. Use `F2` to edit the path, `Enter` in the field to check again, or `Ctrl+R` to reset it. Select **Initialize** (`Ctrl+S`) to save the path and open Profiles. `Esc` cancels without writing. An existing or incomplete store bypasses this screen.
- Run `"$bootstrap" init` to use the current [path configuration](commands.md) without writing settings.
- Run `"$bootstrap" init --data /mnt/ai/llm-recipes` to save an absolute location without opening the terminal UI.

The chooser and `init --data` save the `data` key in `settings.toml` under the XDG configuration root. They do not overwrite an existing file.

If startup or setup cannot confirm storage, select **Inspect storage**. Check the registered and effective paths, the source of the effective data path, and the compatibility finding. **Review save** shows the exact `settings.toml` change. **Save location** saves only an absent setting for a verified store. **Session only** is available when only the platform default differs. The launcher does not ignore an explicit override or replace a different saved path. If you must restore a mount, permissions or configuration, do so before selecting **Recheck**. Cancel exits without starting another initialization.

The authority is `.llm-recipes-authority` in the account home from the system user database. Changing `HOME`, XDG variables or `--data` does not create a second authority. Never move or copy the database, authority or managed directories to bypass a conflict. Restore the registered paths and permissions instead. Use empty, distinct physical directories, not symlinks, with private state and data (`0700`). Use a filesystem with advisory locks, hard links, user extended attributes and Linux no-replace rename. Keep other writers away from this storage.

### Activate the stable command

Set `UV` to the absolute path of the trusted uv executable. Choose a new user-owned command directory separate from storage. If a command already exists, inspect it and resolve the conflict explicitly. Never overwrite an unrelated command. The following operations write state immediately:

```bash
bin="$HOME/.local/llm-recipes-bin"
mkdir -p -m 700 "$bin"
"$bootstrap" init
"$bootstrap" --offline launcher install "$kit" --bin "$bin" \
  --digest "$TRUSTED_DIGEST" --uv "$UV"
"$bin/llm-recipes" --json launcher status
"$bin/llm-recipes" --offline jobs list
"$bin/llm-recipes" tui
```

Use the absolute command or put that directory on `PATH` after checking which command it selects. Keep the original base interpreter available. Do not install packages into, rename or edit a sealed environment. The launcher verifies the command and release before startup. It refuses altered files, unknown database versions and changed storage identities.

## First profile

1. In **Runtimes**, highlight the exact Strata, TabbyAPI or Radiance release. **Available** means the package offers the build inputs. **Registered** means the store has a verified bundle. **Built** means the store has recorded an image; the launcher checks the actual daemon before reuse.
2. Check the transfer, disk estimate and Docker access in **Build requirements**. If Docker inspection needs permission, press **Enter Review build** and respond to the system prompt. This shows the plan without starting it. **Details** (`s`) shows the manifest digest and pinned base. Strata compiles its pinned source. TabbyAPI compiles pinned ExLlamaV3 source. Radiance wraps a pinned base image without compiling source. Press **Enter Build <version>** to approve the displayed work, including any required registration. Follow progress in place. The row shows **Built** on success. No model or service starts.
3. Open **Import model** from **Models** or the profile editor (`Alt+I`). Enter a folder or complete file set and press Enter to inspect. Choose a variant if prompted. Check the name, size and destination. Press Enter on **Copy model** to keep the originals. To use another method, select it with the arrows and press Enter. **Move** requires confirmation before removing the listed originals. Pinned Hugging Face snapshots support only Copy and Symlink. Use **Details** (`s`) for exact paths. Follow progress in place, then press Enter on **Done** or **Use this model** to return. For remote acquisition, use a separate [pinned download review](commands.md#local-import-and-acquisition).
4. In **Profiles**, create a [saved profile](commands.md#profiles-in-the-terminal). Check the device, port, served ID, context, model, settings and optional assets. Resolving a portable document or saving a profile does not start work.
5. Check transfers, reuse, conversions, memory, disk, access and blockers. Choose **Prepare** only if work remains. Follow progress in **Profiles**. Check the device and endpoint before choosing **Start**. If the outcome is uncertain, choose **Check outcome**, not another Start.
6. Use Logs and Connect. **Ready** only confirms the expected model was advertised. **Verify** tests inference. **Monitor** observes host resources. **Benchmark** measures load and needs a [separate optional tool](commands.md#optional-benchmarks-and-reports). Local serving uses loopback; a bridge can still allow outbound traffic. Stop the selected service explicitly. A managed [Pi binding](clients/pi.md#configure-a-running-instance) survives Stop.

Offline review identifies missing bases and blocks source builds that need network inputs. Radiance can build offline if the exact base is present. The launcher can reuse an already verified installation without its build-only base or the packaged bundle. It does not substitute a release or fall back to a different strategy.

For installation strategies, image verification, or release comparison, select the family and open **More → Advanced runtime actions…**.

For an audited offline or custom bundle, press `t` in **Runtimes** and supply the directory and a separately trusted manifest digest. Manual import registers the bundle only. See [runtime commands](commands.md#runtime-registration-and-provisioning) for CLI review and the optional staging example.

GGUF discovery uses the embedded model name when available. The Models list and variant details show the variant, reported preparer and recorded source separately. A preparer reported by the file does not identify where the file came from. To change only the display name, select the model and choose **Rename** (`Ctrl+U`). Rename does not read model files or change profiles.

## Recovery

Select a profile or instance and open **Ctrl+O → Diagnostics**. For a profile, compare the saved GPU, model, enabled assets, runtime, conversions and port with current evidence. For an instance, use the launch snapshot, not the latest profile edit. Check the container, image, mounts, advertised model ID and any managed Pi binding. A mount can still be present when the file contents have changed. Inspect the model, runtime bundle, mounted draft and conversion checks separately. The read-only model listing does not test inference. Retry inspection if access is unavailable; do not assume the resource is gone.

Keep the submission ID and review digest. If admission is unclear, **Check submission** before trying again. Resume an eligible queued Job only after inspecting it. Reconcile uncertain effects against their original resources; never replay them to find out whether they ran. A failed-step retry does not complete steps that never started. See [recovery commands](commands.md#recover-an-interrupted-submission).

Use [Manage](commands.md#cleanup-and-retention) for exact, reviewed cleanup. Export evidence first. Closing the UI does not undo admission, cancel a running Job or stop a service.

Enter your password only at the system `sudo` prompt. In Runtimes, browsing never prompts. A build that needs a terminal grant runs in the launcher session. Keep the launcher open until it finishes. If the grant expires before the worker claims the job, the launcher can prompt again for that same approval. In other read-only views, **Authenticate and inspect** (`a`) repeats only the inspection. With `sudo-rs`, noninteractive Docker commands can renew the active sudo timestamp.

## Upgrade, rollback and uninstall

Close other launcher clients. Finish or reconcile active Jobs and leases. Run `llm-recipes --json launcher status`. Record `active.digest` as `CURRENT`. Check the independent trusted digest and declared schema range of the new kit. Use the same command directory and storage. The following are **alternative actions**, not a sequence to run together:

```bash
llm-recipes --offline launcher install "$NEW_KIT" --bin "$bin" \
  --uv "$UV" --current "$CURRENT" --digest "$NEW_DIGEST"

llm-recipes launcher rollback --current "$CURRENT" --digest "$PREVIOUS"

llm-recipes launcher uninstall --current "$CURRENT"
```

For rollback, refresh `CURRENT` and use the verified `previous.digest` as `PREVIOUS`. The switch checks the staged environment, verifies a SQLite backup and tests both clients on a copy. A rollback selects the previous environment, not an old database. Do not restore a backup over newer writes.

The schema 3 launcher requires a fresh store. It refuses to open or upgrade a schema 1 or 2 store. It does not migrate or delete existing data. Keep the old database, authority and model files intact and use a compatible launcher for that store. Initialize schema 3 only with empty state and data and no existing authority. Changing `--data` alone does not change the authority. There is no managed rollback between different stores.

If an interrupted SQLite write prevents read-only validation, the launcher stops without replaying the rollback journal. Keep the database and journal together for inspection.

If startup cannot validate storage, use **Inspect storage** in the TUI or run `doctor --store` from the trusted bootstrap. For an open launcher, use **Ctrl+O → Diagnostics** with no row selected. Check the paths, observed schema, supported range and remedy. An unknown schema does not prove the store is empty.

After an interruption, check `launcher status` using the stable entry or the trusted bootstrap. Reopen Jobs and compare the active digest. If the old version remains active, repeat the same compatible upgrade with the original expected digests. If the new one is active, do not resubmit. Stop on unverifiable evidence. Keep incomplete stages and backups for inspection.

Uninstall removes only the verified stable command. It does not uninstall Docker, stop services or delete the authority, private versions, backups, optional tool, profiles, models, runtime images or reports. Account for retained space separately.

## Terminal reference

Start at 120×30. The minimum is 80×24. Below that size, enlarge the terminal to resume. Use Tab and Shift+Tab for focus, arrows to select, Enter for the focused control and Esc for Back. To switch workspaces, click a tab or press Left or Right from a workspace list or the tab strip. Use Up or Down in the new list without pressing Tab. Press `Ctrl+O` for More where available. In storage recovery, use `Alt+I` to inspect storage. Use `Ctrl+P` for read-only Help while typing. Outside a text field, `?` also opens Help where shown. The lower bar shows status and actions for the active view. A `^` in a shortcut means Ctrl. Check the focus marker and words as well as color. See the [action reference](ui/actions.md) and [navigation diagram](ui/navigation.md).

These examples use synthetic data, not workstation results:

| Screen | What to check |
| --- | --- |
| [Storage setup](ui/screens/storage.svg) | Selected directory, filesystem and available space |
| [First profile](ui/screens/first-launch.svg) | Empty store and first action |
| [Dashboard](ui/screens/dashboard.svg) | Selected profile and readiness |
| [Preparation](ui/screens/preparation.svg) | Prerequisites, costs and decision |
| [Running Job](ui/screens/running-job.svg) | Progress at 80 columns |
| [Blocked read](ui/screens/blocked.svg) | Cause and recovery instead of an empty list |
| [Logs](ui/screens/logs.svg) | Exact service and Back |
| [Result](ui/screens/result.svg) | Incomplete evidence and units |
| [Removal](ui/screens/removal.svg) | Exact scope and irreversible confirmation |

## Opt-in workstation checks

These are operator actions, not results of the CPU suite. Run only the steps you authorize. Use disposable inputs and unused ports. Record each engine's bundle digest, Docker identity, GPU PCI address, VRAM, host memory, model fingerprint, effective settings, observed peak disk and outcome. Keep credentials and private content out of shared evidence.

1. Check command conflicts and storage ownership. Install in a dedicated account without importing existing data. Run `paths`, `launcher status` and `doctor`. Verify offline startup from an unrelated directory.
2. Check the five workspaces at 80×24, 120×30 and 160×45. Try keyboard and pointer, dark and light terminals, no color, contrast, Help, Back, overflow, and shrinking and restoring a draft.
3. Select each approved starter in Runtimes. Build with no model and confirm no inference. Confirm the actual platform, source pins and immutable image ID.
4. Import a compatible local model. Check that choosing a transfer does not submit work and that **View job** opens the exact admission. Save a profile and prepare twice. For Strata vision, save an independently checked [projector pin](commands.md#local-import-and-acquisition), select it with `F7` and enable vision with `F5`. Saving the pin does not transfer files. Confirm the preparation review before authorizing acquisition. Check offline reuse after preparation. Compare estimates with use. Verify two profiles on one image. Try a second compatible release when available without changing the first profile.
5. In a disposable exercise, interrupt a submission and reopen Jobs. Verify the receipt, queued resume or reconciliation, no duplicate work, and recovery after history clearing. Do not interrupt real work to test recovery.
6. Start, inspect logs and loopback identity, verify inference and monitor telemetry. Check supported optional features separately. Check Pi only with explicit permission and a recoverable private backup.
7. If authorized, validate the independently built BetterBench wheel pair, stream usage, workload, telemetry and native export. Cancel a borrowed and a temporary run separately. Confirm only the temporary service is torn down. Stop the original service explicitly and check any managed endpoint reservation.
8. Preview cleanup with shared references and stopped containers. Verify refusal. If separately authorized, remove only disposable, unreferenced, owned items. Confirm external files remain.
9. Upgrade with a second compatible authenticated kit. Reopen Jobs and profiles. Make a disposable change, roll back, and verify the change survives. If uninstalling, confirm only the managed command disappears.

# Launcher workflows, shared models and runtime selection

## Names and layout

Name a recipe for **the service it runs**, a model for **the source bundle it identifies**, and a runtime release for **the software it builds**. For model-serving recipes use `<service>-<model-variant>`; keep `comfyui` for the model-optional service. Include publisher or quantization where needed to distinguish bundles. Exclude GPU, port and runtime version. Read the model ID and runtime pin from configuration, never by parsing the recipe name.

| Current recipe ID | Target recipe ID |
| --- | --- |
| `qwen3.8-27b-exl3` | `tabbyapi-qwen3.8-27b-exl3` |
| `qwen3.8-27b-gguf` | `lmstudio-qwen3.8-27b-gguf` |
| `qwen3.8-flash-next-gguf-ista-iq3-xxs` | `strata-qwen3.8-flash-next-ista-iq3-xxs` |
| `qwen3.8-flash-next-gguf-unsloth-ud-iq3-xxs` | `strata-qwen3.8-flash-next-unsloth-ud-iq3-xxs` |
| `qwen3.8-flash-next-gguf-unsloth-ud-iq4-xs` | `strata-qwen3.8-flash-next-unsloth-ud-iq4-xs` |
| `comfyui` | `comfyui` |

```text
<data-root>/models/<model-id>/               source shards, tokenizer, config, index
<data-root>/recipes/<recipe-id>/prepared/    generated packs, converted drafts, receipts
```

Two recipes may use the same model ID. Distinct quantizations or coexisting revisions get distinct IDs. Preserve locked filenames inside each bundle. Recipe clean, removal and rollback never delete source bundles. Target fresh installs: no legacy directory fallback, link migration, path registration or model database.

## Dashboard

```text
Recipes   → Readiness | Prepare | Configure launch | Clean artifacts | Remove recipe
Runtimes  → Select exact release or check upstream → Preview → Build image → Job
Instances → Open service | Logs | Stop
Jobs      → Inspect log | Cancel job | Reconcile interrupted operation
```

Prepare uses the selected release and can build it if absent. Configure launch only starts a service. Each form owns its settings. Candidate verification, adoption and rollback are separate CLI actions; building never selects an image for a recipe.

## Phased delivery

Deliver numbered steps in order. For each: write a failing behavior test (or characterize a refactor), implement, obtain independent diff review, fix findings, run `bash scripts/check.sh`, commit and push to `origin/main`. Update help, guides and generated screenshots with the relevant change. Use fixtures, temporary installs and fake upstream/Docker services. The operator performs only the final workstation verification.

### 1. Establish IDs and paths

**Step 1.** Rename catalog directories using the table. Preserve experiment records and baseline/client identities; update references, templates and generated indexes. Map current IDs and supported hardware-suffixed aliases directly to the new IDs. Do not duplicate catalog rows or migrate local files. Check uniqueness, discovery, baseline lookup and links. Keep LM Studio desktop-only.

**Step 2.** Implement the layout for Strata, TabbyAPI and ComfyUI. Verify restored bundles against their source locks or trusted inventories. Coordinate concurrent writers; fetch only approved missing assets, never overwrite conflicting files. Mount sources read-only, write derived outputs separately, and document the exact IQ4_XS and EXL3 restore paths. Test incomplete shards, missing sidecars and recipe removal with a shared source.

### 2. Separate preparation, launch and selection

**Step 3.** Make `p` open preparation options directly; remove **Plan preparation** from Configure launch. Give each form independent draft/vision options where supported. Show the effective root and release. Require preview and approval for preparation; Start performs fresh readiness checks. Test both model-serving and ComfyUI forms, stale previews, tab scope, busy close and cancellation. Authentication must not replay an action.

**Step 4.** Load the canonical recipe before resolving its runtime: published pin or verified local adoption. Adoption must not substitute a trial’s recipe manifest or change another recipe. Readiness, Prepare and Start must agree on the effective selection. Test adoption, rollback and refusal of unknown state from an installed snapshot.

### 3. Prove sharing and removal

**Step 5.** Remove cross-recipe donor dependencies from preparation and trials before retiring transfer logic. Test two compatible consumers using one bundle: prepare and start both, stop both, remove A, restart B. Verify actual mounts, unchanged source files, no copies/links/downloads and separate derived receipts. Test last-consumer removal, unsafe paths, active writers and interrupted removal. Unknown journals block mutation. Keep user-data deletion separately authorized.

### 4. Build independently; verify per recipe

**Step 6.** Expose exact-release and latest-compatible builds by runtime family and variant. Reuse the existing resolver and builder. Show source refs, digest, held components and resource requirements. Lookup leaves no persistent changes. Approval and retry use the reviewed inputs; never retag a selected image. Check installed source identity and registry, provenance, concurrency and recovery. Both build paths must work with no recipe manifests, weights, GPU probe or model root.

**Step 7.** Hand the immutable build ID to the existing trial flow with an executable command scoped to the source checkout, prefix and candidate. Verify the chosen model, recipe, runtime and features before adoption; bind resume to that scope and data root. Test a nondefault installation, two consumers with different verification results, and rollback without re-resolution or rebuild. Image success is not model compatibility.

### 5. Expose runtime management

**Step 8.** Add Runtimes using the CLI’s plans and jobs. Show service, model and effective release separately in the catalog. Test runtime-only builds with no recipe selected, stale approvals, and that navigation never starts work. Document the first-run path: **install → Prepare → Start**.

## Final workstation verification

Keep complete backups outside the data root. After implementation, restore IQ4_XS and EXL3 to the documented model paths and verify before use. Exercise pinned preparation, generation and stop; separately build a candidate, verify, adopt and roll back. Use disposable recipes for the two-consumer removal test. Report the commit, commands, GPU results and any untested runtime/model pairing; CPU fixtures do not establish workstation support.

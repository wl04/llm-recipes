# Create a launcher draft

Use [Actions → Launcher candidate](https://github.com/wl04/llm-recipes/actions/workflows/release.yml) after the version PR merges and the `main` CPU gate passes. Only the repository owner can start a candidate. No signing key, personal token, manual upload or local tag is needed.

## Run and approve

1. **Run workflow** on `main`. Enter the exact package version without `v`. Leave **Draft** off for a dry run: build and test, but do not upload, attest, tag or create a release. For a real candidate, enable **Draft**. This makes the candidate available as an Actions artifact and generates public provenance. Do not put secrets or private data in a candidate.
2. **Review deployments** for `launcher-draft`. Check the run summary for the full commit, version, manifest digest, file hashes and CPU evidence. Download the `candidate` artifact and [verify it](#verify-downloads). Complete the [acceptance evidence](releases.md#acceptance-evidence) against those bytes, including the clean serial gate, installed terminal matrix, independent review and any required workstation results. Record sign-off on the release issue. Approve only that run. This authorizes a **public, protected tag and an unpublished draft**, not publication.
3. **Review the draft** on [Releases](https://github.com/wl04/llm-recipes/releases). Complete its description using the [release notes checklist](releases.md#release-notes-checklist). The attached `release-notes.md` is an immutable build record, not an editable substitute for the description. Check all five assets and the preview flag. Publish manually only after separate approval. Never select latest stable for a preview.

The [workflow](../.github/workflows/release.yml) binds the dispatch to the exact protected `main` tip. The read-only job verifies the required GitHub Actions `checks` in the successful `push` run of `check.yml` for that SHA. It builds once with pinned Python and uv, checks the locked inputs, verifies package contents against the checkout and exercises the exact kit offline outside the checkout. The ZIP contains only the flat kit. The wheel and sdist beside it are byte-identical to those inside it.

Before enabling **Draft**, check for conflicting drafts as the owner. GitHub can hide unpublished drafts from the read-only build token. A dry run cannot rule them out. The approved job repeats the inventory check with write access before tagging; a conflict can stop a run after attestation.

A separate job checks the handoff digest and attests the five files with GitHub OIDC. Only the approved draft job can write repository contents. It verifies the owner approval, tag rules, current tip, CI, version and handoff again before creating the tag. It uploads the verified bytes without installing or executing them. The job checks GitHub's asset digests and final inventory. It does not publish. Dry runs and later dispatches are distinct builds; never transfer approval between them.

## One-time owner setup

Obtain explicit approval before changing settings. Use the repository's **Settings**:

- **Rules → Rulesets:** create an active **tag** ruleset named `Launcher tags`. Target the single pattern `v[0-9]*.[0-9]*.[0-9]*` with no exclusions or bypass actors. Enable only **Restrict updates** and **Restrict deletions**. Leave creation available to the approved workflow. Do not edit `Protect main`. The pattern reserves this tag namespace for launcher versions; `legacy-final` and namespaced runtime tags such as `strata-v0.2.28` do not match. It is a glob, not the version validator.
- **Environments:** create `launcher-draft`. Select **Protected branches only**, require `wl04` as reviewer and allow the owner to approve their own dispatch. Do not add secrets. The workflow also requires a recorded approval from the owner for this run; bypassing the wait is not approval.

With owner access, inspect `gh api repos/wl04/llm-recipes/rulesets` and `gh api repos/wl04/llm-recipes/rulesets/ID` using the new rule ID. Confirm `target: tag`, `enforcement: active`, `bypass_actors: []`, exactly the two rules and the sole include `refs/tags/v[0-9]*.[0-9]*.[0-9]*`. Check `gh api repos/wl04/llm-recipes/rules/branches/main` is unchanged. Repeat this audit after settings changes. GitHub omits bypass actors from responses to tokens without ruleset write access; the workflow does not request administrative rights.

## Verify downloads

Use a trusted GitHub CLI with the [attestation verification options](https://cli.github.com/manual/gh_attestation_verify) below. If unavailable, stop. Obtain `SOURCE_SHA` (full reviewed commit) and `SUMS_SHA256` (digest of `SHA256SUMS`) from the approved run summary or a separate authenticated channel, **not from the downloaded files**. Confirm the tag resolves to this SHA for a published release. Use a fresh private directory containing only the five assets. Do not run downloaded code.

```bash
set -euo pipefail
repo=wl04/llm-recipes
: "${SOURCE_SHA:?reviewed commit}" "${SUMS_SHA256:?approved checksum file digest}"
[[ $SOURCE_SHA =~ ^[0-9a-f]{40}$ && $SUMS_SHA256 =~ ^[0-9a-f]{64}$ ]]
printf '%s  SHA256SUMS\n' "$SUMS_SHA256" | sha256sum --check --strict
for file in SHA256SUMS release-notes.md llm_recipes-*.whl llm_recipes-*.tar.gz llm-recipes-*-offline.zip; do
  gh attestation verify "$file" --repo "$repo" --deny-self-hosted-runners \
    --signer-workflow "$repo/.github/workflows/release.yml" \
    --source-ref refs/heads/main --source-digest "$SOURCE_SHA"
done
sha256sum --check --strict SHA256SUMS
```

Only after all checks pass, extract the verified offline ZIP into a new private directory. Compare `sha256sum kit/release.json` with the `release.json` digest in the verified `release-notes.md` and the approved summary. Use that authenticated digest as `TRUSTED_DIGEST` with the [independently trusted bootstrap](operator-guide.md#install-from-audited-sources). Keep the verification files outside `kit/`. For disconnected hosts, verify on a trusted connected machine and convey the digest separately. A checksum downloaded beside a package alone cannot authenticate it.

## Interrupted runs

One concurrency group serializes releases. Do not use **Re-run jobs**. If the source advances, CI changes, the transfer expires or approval is rejected, inspect Tags, Releases (including drafts) and the run log first. If no tag or release exists, start a fresh dispatch and repeat acceptance. A failed API call can leave a tag, draft or partial upload even if no success was reported.

If any remote output exists, stop. Record the tag target, draft ID, asset names and hashes on the issue. Never move or delete a tag, overwrite assets, resume an uncertain upload or publish a partial draft. Investigate with the owner and prepare a new version for corrections. See [compatibility and recovery](releases.md#compatibility-and-recovery) for published defects.

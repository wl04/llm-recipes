# Launcher release policy

A launcher release is a published [GitHub Release](https://github.com/wl04/llm-recipes/releases) for one protected tag, one reviewed commit and one verified set of artifacts. A milestone groups the issues planned for a version. Neither a completed milestone, a merge to `main` nor a green CI run publishes anything. PyPI publication is out of scope.

## Choose a launcher version

- **Stable:** choose a published final version for routine use. Read its platform, storage and upgrade requirements first.
- **Preview:** choose a GitHub pre-release to test changes. Check the release notes for unverified hardware and upgrade paths. If no final release exists, do not treat a preview as stable.
- **Development:** the [README installation command](../README.md#install) follows the default branch `main`. Different installations can resolve to different commits. Record the resolved commit when reporting a problem.

For a fresh installation from a specific published tag, use Git and uv with CPython 3.14. The tag below is an **example**, not a claim of availability. Replace it with a tag listed on the Releases page and verify the reported version without the `v` prefix.

```bash
uv tool install --python 3.14 git+https://github.com/wl04/llm-recipes.git@v0.2.0a1
llm-recipes --version
```

This pins the launcher source, not a prebuilt wheel or the entire dependency environment. For verified offline installation and managed rollback, use the [audited kit procedure](operator-guide.md#install-from-audited-sources) instead. Do not overwrite an existing managed command with a tool install.

## Version and artifact identity

Publish only this subset of [PEP 440](https://packaging.python.org/en/latest/specifications/version-specifiers/): `MAJOR.MINOR.PATCH` with an optional preview suffix. For previews append `aN`, `bN` or `rcN` with a positive, increasing sequence number within each stage. Stages are optional. Publish versions in increasing order. Use exactly `v` plus the [project version](../pyproject.toml) for the Git tag; never publish a development build or create alternate tags for the same version.

| Package version (examples) | Git tag | Channel |
| --- | --- | --- |
| `0.2.0.dev0` | None | Development only |
| `0.2.0a1` | `v0.2.0a1` | Alpha preview |
| `0.2.0b1` | `v0.2.0b1` | Beta preview |
| `0.2.0rc1` | `v0.2.0rc1` | Release candidate |
| `0.2.0` | `v0.2.0` | Stable |
| `0.2.1` | `v0.2.1` | Compatible fix |

For `v0.2.0a1`, the wheel is `llm_recipes-0.2.0a1-py3-none-any.whl` and the source distribution is `llm_recipes-0.2.0a1.tar.gz`. The package metadata, `llm-recipes --version` and `release.json` must all identify `0.2.0a1`. GitHub's automatic source archives are not the built source distribution. A stable release needs its own build and acceptance, not a renamed preview.

## Compatibility and recovery

- **Interface:** preserve documented [CLI options, exit codes and JSON contracts](commands.md) in patch releases. Use minor releases for features. Announce incompatible changes and provide migration instructions; require a minor bump before 1.0 or a major bump thereafter. Version incompatible data formats explicitly, independently of the package version.
- **Profiles and runtimes:** preserve saved selections, settings and resource identities. Report unavailable or unsupported pins rather than substituting defaults. Launcher versions do not select new runtime bundles, model revisions or optional tools. Verify those inputs separately against their trusted identities.
- **Offline kits:** use the manifest, locked wheels and source distribution from one verified kit. Do not mix versions or add files. Reject unsupported manifest formats, missing or extra files and mismatched hashes.
- **SQLite:** declare the minimum, maximum and writer schema versions. Both the candidate and the rollback client must be able to read **and write** the live store. Check the declared readable range and writer against the registered store before staging. Verify a backup and rehearse both clients on a copy. Schema 3 requires a fresh store; refuse activation with a schema 1 or 2 store, or with a rollback client that cannot read and write schema 3. See [R3: Upgrade compatibility](architecture/launcher.md#r3-upgrade-compatibility).

If a release is broken, stop promotion, warn users on the release page and link a tracking issue. Identify affected versions, safe actions and a known-good target if verified. Never move, delete or reuse a release tag, or replace published artifacts. Ship corrections under a new version. For a managed installation, [inspect activation and Jobs before rollback](operator-guide.md#upgrade-rollback-and-uninstall). Switch only to a verified, compatible previous environment. Never overwrite newer data with a backup, replay uncertain work or assume that reinstalling an older wheel reverses a migration.

## Prepare and publish

Use the [manual release workflow](release-workflow.md) to build, verify and attest a candidate, then create the tag and draft after approval. Publication is separate.

1. **Prepare a PR.** Branch from `main` using the [issue workflow](project-instructions.md#issue-driven-development). Update the package version, regenerate affected locks with the pinned tools and prepare release notes. Do not maintain a permanent release branch. Require the up-to-date PR's `checks` aggregate and independent review.
2. **Freeze the candidate.** After merge, record the full commit SHA on `main` and its successful `checks` run. Build from a clean checkout of that SHA, not a moving branch. Use the [kit builder](../scripts/build_release.py) with locked inputs. Retain the wheel, source distribution, offline kit, SHA-256 checksums and provenance attestations or signatures that users can verify independently. Keep verification sidecars outside the flat kit. Exclude model weights, runtime images and benchmark datasets.
3. **Obtain candidate sign-off.** Complete the evidence below. Present the commit, proposed tag, exact artifact digests, manifest digest, verification instructions and known limits to the maintainer and record their sign-off. Stop on conflicting tags, incomplete evidence or any mismatch. Changes to the source or artifacts invalidate sign-off; repeat affected checks and the integrated gate.
4. **Tag and review a draft.** Confirm protection against tag updates and deletion. Only a maintainer or explicitly authorized release workflow may create the tag, with explicit approval for that exact commit. Verify the tag resolves to the recorded SHA. Attach the accepted bytes to a draft without rebuilding. Review the notes, digests and channel. Mark previews as pre-releases, never latest stable.
5. **Publish only with explicit maintainer approval of the draft.** Tag approval alone is not publication approval. Verify the public tag, download hashes, provenance, channel and isolated installation, including `llm-recipes --version`. Record the release URL and results on the release issue. Keep the issue open with the `validation` label until verification succeeds.

## Acceptance evidence

Record the revision, commands, environment, results, limitations and reviewer findings on the release issue or PR. Use isolated storage and sanitized evidence. For every candidate:

- **CPU gate:** run `bash scripts/check.sh` serially in a clean environment. Retain the [release acceptance results](architecture/launcher.md#release-acceptance), including all three simulated adapters, offline activation, generated references and failure recovery. A passing PR matrix does not replace the clean serial run.
- **Exact artifacts:** verify the staged files, package inventories, locked wheels, checksums and provenance against the approved source and builder. Obtain the SHA-256 of `release.json` through a separate authenticated channel. Use an independently trusted bootstrap to verify the kit before running its code. A checksum beside the download alone is insufficient. Test the actual candidate kit offline and the candidate wheel outside the checkout, not just a rebuild made by CI.
- **Installed terminal:** prove imports resolve to the installed wheel. Exercise the full [terminal acceptance matrix](architecture/terminal.md#acceptance-matrix), including both input modes at both principal sizes, other supported sizes, undersize recovery and installed journeys. Inspect rendered output. Report repeated cases separately from the CPU gate.
- **Upgrade and review:** test interrupted migration and activation with real SQLite. Verify profiles, receipts and claims survive without duplicate work. Name the actual version pairs tested. Synthetic clients do not prove compatibility with a previous release; if none exists, state that limitation. Obtain independent review of packaging, persistence, execution uncertainty, authentication, cleanup, accessibility and failure reporting.

**Stable promotion also requires workstation evidence** for the candidate and supported engines under [workstation acceptance](https://github.com/wl04/llm-recipes/issues/5). Follow the [opt-in checklist](operator-guide.md#opt-in-workstation-checks) with separate authorization for each live operation. A preview may ship with outstanding workstation checks only if the notes identify them as unverified. CPU fixtures do not establish real downloads, Docker builds, GPU fit or inference, physical terminal readability, client writes, benchmark performance, cleanup or workstation upgrades.

## Release notes checklist

- Changes, fixes, breaking changes and known limitations, with links to relevant issues.
- Version, tag, full commit SHA, release channel and supported prerequisites.
- Installation and authenticity checks, artifact names, hashes and trusted provenance.
- Schema range, writer version, supported upgrade pairs, migration steps and rollback limits.
- Tested platforms, devices and runtime identities; separate simulations, measured outcomes and untested cases.

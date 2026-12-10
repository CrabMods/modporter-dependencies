# ModPorter dependencies

Shared Gradle and Maven setup for ModPorter, CI, and the real mod projects used in migration benchmarks. Python 3.11 or newer is required. Use the Java version required by the project being built.

All configurations live on the default branch. Each [pipeline directory](pipelines/) contains its inputs and endpoints for that build or migration route. Use the directory name as `--pipeline`. To see its contents without downloading anything, run `python -B modporter_dependencies.py describe --pipeline <name>`.

## Prepare a build

Check out the dependency repository at the same revision pinned by the ModPorter CI workflow. Use a separate Gradle user home for each concurrent agent.

```sh
export GRADLE_USER_HOME="$PWD/.gradle-modporter"
python -B /path/to/modporter-dependencies/modporter_dependencies.py prepare \
  --pipeline modporter-ci --project /path/to/modporter --gradle-home "$GRADLE_USER_HOME"
```

For a generated project or a source mod, use `--wrapper /path/to/gradle/wrapper/gradle-wrapper.properties` in place of `--project`. Repeat `--wrapper` for additional projects. Run the usual build using the same `GRADLE_USER_HOME`.

The setup keeps each wrapper's Gradle version and original URL. It checks the distribution ZIP against the pinned SHA-256, tries alternate sources on failure, and puts the verified ZIP in the location expected by that wrapper. A wrapper version outside the catalog needs a SHA-256 in the wrapper properties. `--archive-cache` lets agents reuse verified downloads while keeping separate Gradle homes. Set `MODPORTER_ARCHIVE_BASE` to an HTTPS archive endpoint reachable by your runner if its network requires one.

[The CrabMods Gradle release](https://github.com/CrabMods/modporter-dependencies/releases/tag/gradle-distributions-v1) serves the original Gradle 8.14.4, 9.2.0, and 9.2.1 binary ZIPs. The bootstrap tries those assets before upstreams and verifies them against Gradle's published SHA-256. Each ZIP keeps Gradle's original license and notices.

Gradle 8.10.2 has [its own release](https://github.com/CrabMods/modporter-dependencies/releases/tag/gradle-8.10.2). The other pinned distributions are in the [Gradle archive catalog release](https://github.com/CrabMods/modporter-dependencies/releases/tag/gradle-catalog-v2). Maven bundles have one release per tool and version. See [maven-bundles.json](maven-bundles.json) for the exact package names and checksums.

The Gradle init script chooses Maven Central and Plugin Portal routes using known Kotlin 1.9.22 metadata. Gradle then resolves the plugin marker, implementation, and transitive dependencies through those repositories. For runners with distinct network policies, use `--central official|google` or `--portal official|aliyun` to select a route explicitly. Loader and mod repositories remain declared by their respective builds.

## Prepare a Forge sample

```sh
python -B /path/to/modporter-dependencies/modporter_dependencies.py fetch \
  --pipeline forge-1.16.5-to-1.18.2 --directory "$PWD/forge-inputs"
```

Add `--inputs-dir` to `prepare` to fetch the route's named inputs in the same call. Each archive pin is verified against the [Gradle release checksums](https://gradle.org/release-checksums/) or the [Forge download index](https://files.minecraftforge.net/). Minecraft game inputs come from authorized upstreams, and the loader build resolves its mappings and patches. CI uses the composite action's `prepare`, `fetch`, and `init` modes for the normal build and isolated release gate.

Routes that declare Maven files stage them under `maven/` and preserve their published coordinates. The Forge 1.12.2 to 1.16.5 profile fetches the OpenBlocks dependencies from [the CrabMods OpenMods release](https://github.com/CrabMods/modporter-dependencies/releases/tag/openmods-legacy-v1) first. It verifies SHA-256 and can fall back to the original OpenMods repository. Calc 0.3 is available as a JAR, so the route enables artifact metadata fallback.

Record the failing URL or Maven coordinate when a new source project exposes a dependency problem. Benchmark acceptance still requires its existing compile and native runtime checks.

## Prefetch all shared inputs

Use a dedicated local dependency cache. The prefetcher verifies the published digests and writes a separate receipt for each group of files. Re-running it verifies and reuses the downloaded bytes.

```sh
python -B modporter_dependencies.py fetch --all-catalogued --directory "$DEPENDENCY_CACHE"
python -B prefetch_platform.py "$DEPENDENCY_CACHE" java
python -B prefetch_platform.py "$DEPENDENCY_CACHE" minecraft
python -B prefetch_platform.py "$DEPENDENCY_CACHE" loaders
```

The Java cache includes the Windows and Linux x64 JDKs for the current build matrix. The Minecraft command derives the game versions from `pipelines/` and downloads the official client/server files, mappings, libraries and asset objects into `local-runtime/`. Keep the game inputs local. The loader command follows the pinned installer and userdev manifests and fetches the mapping and patch tools they require.

To download a specific mod's Gradle graph, prepare its Wrapper with an isolated `GRADLE_USER_HOME` and run the following in that project's existing checkout.

```sh
./gradlew prefetchModPorterDependencies --continue --no-configuration-cache \
  --init-script /path/to/modporter-dependencies/prefetch-project.init.gradle \
  --project-cache-dir "$DEPENDENCY_CACHE/project-cache" \
  "-Dmodporter.prefetch.buildRoot=$DEPENDENCY_CACHE/build-output"
```

Give concurrent projects separate project-cache and build-output paths. Run the same task with `--offline` to verify the cached graph. Use `-Dmodporter.prefetch.mavenPath=/path/to/local/maven` to include a verified local Maven repository, such as a team's unpublished port artifacts.

## Request or prepare dependencies in GitHub Actions

Run **Prepare dependencies** with a pipeline name or Maven bundle name. It restores matching cached inputs, verifies them against the checksums in Git, and uploads a `dependency-inputs` artifact. A developer restricted to Actions artifact downloads can import this output with the run ID and reuse its ZIPs and Maven files.

```sh
gh workflow run prepare-dependencies.yml -R CrabMods/modporter-dependencies -f maven_bundle=kotlin-1.9.22
gh run download RUN_ID -R CrabMods/modporter-dependencies -n dependency-inputs -D dependency-inputs
```

For a missing Maven coordinate, run **Prepare dependencies** with its origin and exact coordinate. For a Maven POM or Gradle module descriptor, append `@pom` or `@module`. The run checks the upstream file and returns its URL, size, and SHA-256 as a receipt. Add approved files to a pipeline manifest and pin their exact names and checksums in [dependency-release-plans.json](dependency-release-plans.json) before promoting them. Use **Release approved dependencies** with the approved release key and a run containing the files. It reuses matching Release attachments and verifies their digests after upload.

Pass `inputs-directory: dependency-inputs` to the composite Action to reuse the downloaded artifact. With the Python CLI, use `--inputs-dir dependency-inputs --archive-cache dependency-inputs` with the project's Wrapper and Gradle home. Reproduce the exact Wrapper, settings plugins and build plugins on an empty cache when adding a coverage claim. Offline execution also requires the project's full build and game input graph.

## Track missing dependencies

Append a request with a unique `id` to [dependency-requests.json](dependency-requests.json). Use `coordinate` for a Maven file or `asset` for a standalone Release attachment. Add the exact official `url` to download and publish it automatically. Add `sha256` if you have an independently verified SHA-256. Use `release` instead of `url` to check an existing Release tag.

```json
{
  "id": "backport-missing-moddev-inputs",
  "pipeline": "neoforge-26.1.2-to-forge-1.20.1",
  "note": "createMinecraftArtifacts needs the configuration and sources",
  "files": [
    {
      "coordinate": "net.neoforged:neoforge:21.1.230:moddev-config@json",
      "url": "https://maven.neoforged.net/releases/net/neoforged/neoforge/21.1.230/neoforge-21.1.230-moddev-config.json",
      "sha256": "56bf4c2eef04f6afd41b9349d35c6fa5a8914755dc53a147f6d01871e79b0ef2"
    },
    {"coordinate": "net.neoforged:neoforge:21.1.230:sources"}
  ]
}
```

With `pipeline`, Maven files must be available through a bundle or hosted Maven file pinned by that pipeline, and standalone archives must appear in its archive list. Omit `pipeline` to check all shared Releases for an exact file. Record POMs, Gradle module metadata, classifiers and transitive files as separate entries when the build requests them.

[Check dependency requests](.github/workflows/check-dependency-requests.yml) runs after queue changes and dependency publishing workflows. It accepts exact Maven URLs under the configured upstream repositories and standalone Gradle or Forge archives with repository pins. It verifies the supplied SHA-256 and any upstream checksum sidecar. With no supplied SHA-256, an upstream SHA-256 or SHA-1 is required. The Release includes the original files, `SHA256SUMS` and `PROVENANCE.json`, including the official upstream checksum when available. Minecraft game inputs continue to come from official sources into runner-local caches.

After publishing and verifying the Release, the Action pins the checksum and download in the named pipeline. It downloads the public assets again and checks every requested file. For files under a pipeline's `runner_maven` list, the check stages the original Mojang files in a temporary Maven repository and verifies their pinned SHA-256. The composite Action stages those files during `prepare` and `init`. The shared `fetch` command packages Release inputs for download, while runner-local files stay on the machine running Gradle. A request is removed when all its files pass. Remaining requests stay in the JSON and make the Action fail. The `dependency-requests-report` artifact includes verification results and publication errors. The current pipeline manifest takes effect in a ModPorter checkout once its composite Action reference is updated to that revision of this repository.

## Verify a Release download

Every dependency release includes `SHA256SUMS` for its published files and `PROVENANCE.json` for their upstream sources and checksums. Download the asset and these verification files from the same Release page. On a system with GNU coreutils, run `sha256sum --ignore-missing -c SHA256SUMS` in the download directory.

`upstream-published-checksum` records a digest published by the upstream and verified against the file. For upstream SHA-1, the manifest preserves the SHA-1 separately and gives the SHA-256 of the verified bytes for local checks. `matched-upstream-download` records the SHA-256 of the bytes downloaded from the upstream when a checksum sidecar was unavailable. For a Maven bundle assembled by CrabMods, the outer SHA-256 covers the ZIP and the component entries preserve the upstream checksums. The release workflow requires matching records in [release-provenance.json](release-provenance.json) before uploading.

## Mirror original upstream versions

Run **Mirror upstream dependencies** with a tool name and comma-separated versions. GitHub downloads from the fixed sources in [upstream-mirror-sources.json](upstream-mirror-sources.json), checks the original bytes, and publishes a Release with `SHA256SUMS` and `PROVENANCE.json`. The job downloads and packages files in temporary runner storage.

```sh
gh workflow run mirror-upstream-dependencies.yml -R CrabMods/modporter-dependencies \
  -f tool=forge-userdev -f versions=1.18.2-40.3.0
gh workflow run mirror-upstream-dependencies.yml -R CrabMods/modporter-dependencies \
  -f tool=fabric-api -f versions=history -f games=1.20.1,1.21.1,26.1.2
```

The workflow summary lists the resulting Release tags. Exact version requests have predictable tags such as `upstream-forge-userdev-1.18.2-40.3.0`. History requests enumerate official published versions and group them into batches. Fabric API, Yarn and Intermediary history follow the provided Minecraft versions. Use `python -B mirror_upstream.py locate --tool fabric-loader --version 0.16.14` to find the Release and checksum links for an exact version. The Maven ZIPs open into a `maven/` directory with original Maven paths, POMs and available published variants. Fabric API releases include the component versions declared by their POMs. A mirror release records dependency file availability. Build compatibility and runtime validation each require their own run.

## Check project dependency coverage

[Project dependency coverage](.github/workflows/project-dependency-coverage.yml) runs the projects pinned in [project-dependency-cases.json](project-dependency-cases.json) with their Gradle and Java versions. The source project cases run dependency resolution and `compileJava`, capture each Maven file Gradle resolved, and compare its path and SHA-256 with the candidate ZIP. For the listed loader coordinates, the coverage check also follows the artifact variants in the published `.module` file and verifies their digests. A second run extracts the ZIP as a Maven repository and runs the same tasks with `--offline` and a fresh Gradle home. Official game inputs used during the replay stay on the runner.

The workflow uploads the verified case ZIP and its `COVERAGE.json` receipt. Enable the `publish` input to publish after all selected checks pass. [Replay source project dependencies](.github/workflows/replay-project-dependencies.yml) checks the published ZIP against a fresh resolution of the original project. Its `PROJECT-COVERAGE.json` and Gradle logs identify missing files and task failures. Toolchain fixture results cover the fixture's declared inputs. Source project results cover the pinned revision, runner platform and executed tasks.

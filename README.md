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

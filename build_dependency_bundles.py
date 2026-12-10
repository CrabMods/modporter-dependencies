"""Build and mechanically verify the Maven closure of a pinned project toolchain."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest, sha1, sha256
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
import sys
from urllib.error import URLError
from urllib.request import build_opener
from zipfile import ZipFile, ZipInfo

from dependency_intake import coordinate_path, github, render_verification_files, upstream_checksum, verify_readback
from mirror_upstream import FILENAME, MirrorRedirects, open_upstream, receive, small_response
from modporter_dependencies import MAVEN_BUNDLES, ROOT, stage_maven_bundle, write_init
from pack_maven_bundle import license_inventory, mvn_files, write_bundle

CASES = json.loads((ROOT / "project-dependency-cases.json").read_text(encoding="utf-8"))
for case in list(CASES.values()):
    if parent := case.get("extends"):
        inherited = CASES[parent]
        required = [*inherited["required"], *case.get("required", [])]
        for key, value in inherited.items():
            case.setdefault(key, value)
        case["required"] = required
CENTRAL = "https://repo.maven.apache.org/maven2/"
PORTAL = "https://plugins.gradle.org/m2/"
NEOFORGE = "https://maven.neoforged.net/releases/"
FABRIC = "https://maven.fabricmc.net/"
FORGE = "https://maven.minecraftforge.net/"
MOJANG_META = "https://maven.neoforged.net/mojang-meta/"
GAME_MAVEN_PREFIXES = ("maven/net/minecraft/", "maven/com/mojang/")
PROJECT_TASKS = ("prefetchModPorterDependencies", "compileJava")


def check_pins(case, source):
    project = case.get("project")
    if not project:
        return
    if source is None:
        raise ValueError("Give the pinned project checkout to verify its dependency settings")
    actual = subprocess.check_output(["git", "-C", str(source), "rev-parse", "HEAD"], text=True).strip()
    if actual != project["ref"]:
        raise ValueError(f"Project checkout does not match the pinned revision {project['ref']}")
    for relative, pins in project["pins"].items():
        content = (source / relative).read_text(encoding="utf-8")
        for literal in pins:
            if literal not in content:
                raise ValueError(f"Project dependency pin changed in {relative}: {literal}")
    if preflight := project.get("preflight"):
        subprocess.run([sys.executable, preflight], cwd=source, check=True)


def plugin_block(plugins, apply):
    return "plugins {\n" + "".join(
        f"    id '{name}' version '{version}'" + ("\n" if apply else " apply false\n")
        for name, version in plugins.items()
    ) + "}\n"


def write_fixture(work, case):
    work.mkdir()
    sources = [*case["repositories"], CENTRAL, PORTAL]
    repos = "".join(f"    maven {{ url = '{url}' }}\n" for url in sources)
    (work / "settings.gradle").write_text(
        "pluginManagement { repositories {\n" + repos + "} }\n"
        + plugin_block(case.get("settings_plugins", {}), True)
        + "rootProject.name = 'dependency-coverage-fixture'\n", encoding="utf-8")
    runtime = case.get("maven", ())
    files = case.get("direct", ())
    capabilities = case.get("capabilities", {})
    (work / "build.gradle").write_text(
        plugin_block({"java": "", **case.get("build_plugins", {})}, False)
        .replace("    id 'java' version '' apply false\n", "    id 'java'\n")
        + "repositories {\n" + repos + "}\n"
        + "configurations { directFiles { transitive = false }; runtimeTools }\n"
        + "dependencies {\n"
        + "".join(f"    runtimeOnly '{coordinate}'\n" for coordinate in runtime)
        + "".join(f"    directFiles '{coordinate}'\n" for coordinate in files)
        + "".join(f"    runtimeTools('{coordinate}') {{ capabilities {{ requireCapability('{capability}') }} }}\n"
                  for coordinate, capability in capabilities.items())
        + "}\n"
        + "tasks.register('verifyDependencyInputs') {\n"
        + "    doLast {\n"
        + "        def artifacts = configurations.runtimeClasspath.files + configurations.directFiles.files + configurations.runtimeTools.files\n"
        + "        artifacts.sort().each { println('RESOLVED_INPUT ' + it.name) }\n"
        + "    }\n}\n", encoding="utf-8")


def run_gradle(gradle, work, home, log, tasks, offline=False):
    command = [gradle, *tasks, "--no-daemon", "--no-configuration-cache", "--max-workers=2", "--console=plain",
               "--project-cache-dir", str(home / "project-cache")]
    if offline:
        command.append("--offline")
    env = dict(os.environ, GRADLE_USER_HOME=str(home))
    with log.open("wb") as output:
        try:
            result = subprocess.run(command, cwd=work, env=env, stdout=output, stderr=subprocess.STDOUT, timeout=600)
            code = result.returncode
        except subprocess.TimeoutExpired:
            code = 124
    if code:
        print(log.read_text(encoding="utf-8", errors="replace")[-14000:])
    return code


def check_required(case, paths):
    available = set(paths)
    required = {"maven/" + coordinate_path(coordinate) for coordinate in case["required"]}
    if missing := required - available:
        raise ValueError("Dependency coverage incomplete:\n" + "\n".join(sorted(missing)))


def upstreams(path):
    if path.startswith("net/neoforged/minecraft-dependencies/"):
        return [MOJANG_META]
    if path.startswith("org/parchmentmc/data/"):
        return [NEOFORGE]
    if path.startswith(("net/neoforged/", "net/neoforged/gradle/")):
        return [NEOFORGE, PORTAL]
    if path.startswith(("net/fabricmc/", "fabric-loom/")):
        return [FABRIC, NEOFORGE]
    if path.startswith(("net/minecraftforge/", "de/oceanlabs/mcp/")):
        return [FORGE, NEOFORGE]
    if path.startswith(("org/gradle/toolchains/", "gradle/plugin/")):
        return [PORTAL, CENTRAL]
    return [CENTRAL, NEOFORGE, PORTAL, FABRIC, FORGE]


def verify_origin(entry):
    name, data = entry
    path = name.removeprefix("maven/")
    digest = sha256(data).hexdigest()
    legacy = sha1(data, usedforsecurity=False).hexdigest()
    recorded = []
    for base in upstreams(path):
        url = base + path
        try:
            opener = build_opener(MirrorRedirects())
            evidence = upstream_checksum(opener, url, digest, legacy)
            if evidence["evidence"] == "upstream-published-checksum":
                return name, {"sha256": digest, "upstream_url": url, **evidence}
            recorded.append(url)
        except (URLError, OSError, ValueError):
            continue
    for url in recorded:
        try:
            with open_upstream(url, 25) as response:
                actual = sha256()
                for chunk in iter(lambda: response.read(1024 * 1024), b""):
                    actual.update(chunk)
            if actual.hexdigest() == digest:
                return name, {"sha256": digest, "upstream_url": url, "evidence": "matched-upstream-download"}
        except (URLError, OSError, ValueError):
            continue
    raise ValueError(f"Could not verify the original published bytes for {path}")


def project_tasks(root, case, offline=False):
    tasks = [*PROJECT_TASKS, "--init-script", str(ROOT / "prefetch-project.init.gradle"),
             f"-Dmodporter.prefetch.buildRoot={root}"]
    if offline and case.get("neogradle_game_downloads"):
        tasks.append("-Dmodporter.prefetch.neogradleGameDownloads=true")
    return tasks


def collect_loader_variants(case, entries, root):
    records = {}
    for coordinate in case.get("complete_loader_variants", ()):
        metadata = PurePosixPath("maven", coordinate_path(coordinate + "@module"))
        origin = upstreams(metadata.as_posix().removeprefix("maven/"))[0]
        document = json.loads(entries[metadata.as_posix()])
        for variant in document["variants"]:
            for artifact in variant.get("files", ()):
                filename = artifact["url"]
                if not FILENAME.fullmatch(filename) or not filename.startswith(metadata.stem + "-"):
                    raise ValueError(f"Unexpected loader variant in {metadata}: {filename}")
                name = metadata.with_name(filename).as_posix()
                expected = artifact["sha256"]
                if name not in entries:
                    file = root / "loader-variants" / name
                    records[name] = receive(origin + name.removeprefix("maven/"), file, expected)
                    entries[name] = file.read_bytes()
                if sha256(entries[name]).hexdigest() != expected:
                    raise ValueError(f"Loader variant differs from its Gradle module metadata: {name}")
    return records


def read_candidate(archive, expected):
    names = [name for name in archive.namelist() if name.startswith("maven/") and not name.endswith("/")]
    if len(names) != len(set(names)):
        raise ValueError("Duplicate Maven file paths in dependency ZIP")
    missing = sorted(expected.keys() - set(names))
    if missing:
        raise ValueError("Missing Maven files from the original resolution:\n" + "\n".join(missing))
    for name in names:
        path = PurePosixPath(name)
        if (path.as_posix() != name or ".." in path.parts or ":" in name or "\\" in name
                or name.startswith(GAME_MAVEN_PREFIXES)):
            raise ValueError(f"Unexpected Maven path in dependency ZIP: {name}")
        with archive.open(name) as file:
            digest = file_digest(file, "sha256").hexdigest()
        if digest != expected.get(name):
            raise ValueError(f"Maven file differs from the original resolution: {name}")
    return names


def replay_candidate(zip_path, expected, restricted, root, gradle, source, tasks, game_cache):
    home = root / "offline-home"
    home.mkdir()
    repo = root / "replay-repository"
    repo.mkdir()
    with ZipFile(zip_path) as archive:
        for name in read_candidate(archive, expected):
            archive.extract(name, repo)
    for name, data in restricted.items():
        path = repo / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    # NeoGradle reads the Mojang launcher and version manifests even in offline mode.
    # Carry only these game inputs across, with no Gradle Maven files or resolution state.
    if game_cache.is_dir():
        for metadata in (game_cache / "launcher_metadata.json", *game_cache.glob("versions/*/metadata.json")):
            if metadata.is_file():
                path = home / "caches/minecraft" / metadata.relative_to(game_cache)
                path.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(metadata, path)
    write_init(home / "init.d" / "bundle.gradle", "official", "official",
               plugin_repositories=[(repo / "maven").resolve().as_uri()])
    return run_gradle(gradle, source, home, root / "offline.log", tasks, offline=True)


def make_bundle(case_name, source, root, gradle):
    case = CASES[case_name]
    check_pins(case, source)
    root.mkdir(parents=True, exist_ok=True)
    fixture = root / "fixture"
    online_cache = root / "download-home"
    online_cache.mkdir()
    if case.get("project_closure"):
        if run_gradle(gradle, source, online_cache, root / "online.log",
                      project_tasks(root.resolve() / "online-build", case)):
            raise ValueError(f"Actual project dependency resolution or compilation failed for {case_name}")
        replay = source
        tasks = project_tasks(root.resolve() / "offline-build", case, offline=True)
    else:
        write_fixture(fixture, case)
        if run_gradle(gradle, fixture, online_cache, root / "online.log", ["verifyDependencyInputs"]):
            raise ValueError(f"Online dependency resolution failed for {case_name}")
        replay = root / "offline-fixture"
        write_fixture(replay, case)
        tasks = ["verifyDependencyInputs"]
    resolved = mvn_files(online_cache / "caches/modules-2/files-2.1")
    entries = {name: data for name, data in resolved.items() if not name.startswith(GAME_MAVEN_PREFIXES)}
    restricted = {name: data for name, data in resolved.items() if name.startswith(GAME_MAVEN_PREFIXES)}
    variants = collect_loader_variants(case, entries, root)
    observed = {name: sha256(data).hexdigest() for name, data in sorted(entries.items())}
    check_required(case, entries)

    with ThreadPoolExecutor(max_workers=12) as pool:
        records = dict(pool.map(verify_origin, sorted((name, data) for name, data in entries.items() if name not in variants)))
    records.update(variants)
    for item in case.get("sources", ()):
        relative = f'sources/{item["filename"]}'
        file = root / relative
        proof = receive(item["url"], file)
        entries[relative] = file.read_bytes()
        records[relative] = proof
    notices = (ROOT / "LICENSE").read_bytes()
    entries["licenses/Apache-2.0.txt"] = notices
    entries["licenses/component-licenses.json"] = (json.dumps(license_inventory(entries), indent=2) + "\n").encode()
    manifest = {name: sha256(data).hexdigest() for name, data in sorted(entries.items())}
    entries["SHA256SUMS.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
    output = root / f"{case_name}-maven.zip"
    write_bundle(output, entries)
    if replay_candidate(output, observed, restricted, root, gradle, replay, tasks, online_cache / "caches/minecraft"):
        raise ValueError(f"Candidate ZIP failed the empty-cache offline replay for {case_name}")

    receipt = {
        "case": case_name, "project": case.get("project"), "gradle": case["gradle"], "java": case["java"],
        "required_maven_files": case["required"], "verified_offline_fresh_cache": True,
        "replay_source": "candidate-zip", "maven_files": len(observed),
        "expected_maven_sha256": observed,
    }
    if case.get("project_closure"):
        receipt["actual_project_tasks"] = list(PROJECT_TASKS)
        receipt["official_game_files_kept_in_the_runner"] = sorted(restricted)
    with ZipFile(output, "a") as archive:
        archive.writestr(ZipInfo("COVERAGE.json"), json.dumps(receipt, indent=2) + "\n")
    asset = {
        "sha256": file_hash(output), "evidence": "generated-maven-bundle",
        "components": records, "coverage": receipt,
    }
    render_verification_files(case.get("release", case_name), {output.name: asset["sha256"]}, {output.name: asset}, root)
    print(f"{case_name}: {len(observed)} Maven files verified from the candidate ZIP with an empty Gradle cache")


def publish(case_name, folder, repository, ref):
    case = CASES[case_name]
    release = case.get("release", case_name)
    assets = json.loads((folder / "PROVENANCE.json").read_text(encoding="utf-8"))
    if assets["release"] != release:
        raise ValueError("Artifact receipt is from a different coverage case")
    name = f"{case_name}-maven.zip"
    file = folder / name
    expected = assets["assets"][name]["sha256"]
    actual = file_hash(file)
    if actual != expected:
        raise ValueError(f"Bundle checksum mismatch {file}")
    with ZipFile(file) as archive:
        receipt = json.loads(archive.read("COVERAGE.json"))
        if (receipt["case"] != case_name or receipt["verified_offline_fresh_cache"] is not True
                or receipt.get("replay_source") != "candidate-zip"
                or receipt["project"] != case.get("project") or receipt["gradle"] != case["gradle"]
                or receipt["java"] != case["java"] or assets["assets"][name]["coverage"] != receipt):
            raise ValueError("No candidate ZIP replay receipt for the expected dependency case")
        if case.get("project_closure") and receipt.get("actual_project_tasks") != list(PROJECT_TASKS):
            raise ValueError("The pinned source project did not pass the required Gradle tasks")
        observed = receipt["expected_maven_sha256"]
        manifest = json.loads(archive.read("SHA256SUMS.json"))
        components = assets["assets"][name]["components"]
        if ({path: digest for path, digest in manifest.items() if path.startswith("maven/")} != observed
                or any(components.get(path, {}).get("sha256") != digest for path, digest in observed.items())):
            raise ValueError("The release manifest or provenance differs from the resolved Maven graph")
        check_required(case, read_candidate(archive, observed))
    verification = render_verification_files(release, {name: actual}, assets["assets"], folder)
    existing = subprocess.run(["gh", "api", f"repos/{repository}/releases/tags/{release}"],
                              capture_output=True, encoding="utf-8")
    if existing.returncode and "HTTP 404" in existing.stderr:
        github("release", "create", release, str(file), *[str(path) for path in verification.values()],
               "--repo", repository, "--target", ref, "--title", release, "--latest=false",
               "--notes", f"Verified exact toolchain inputs from an empty Gradle cache using the package's Maven layout."
                          f"\n\nProducer workflow commit: {ref}.\n\n"
                          "The coverage receipt identifies the source pins, exact Gradle version, and checks performed.")
    else:
        existing.check_returncode()
    verify_readback(repository, release, {name: actual, **{n: file_hash(p) for n, p in verification.items()}})


def verify_project(case_name, source, root, gradle):
    case = CASES[case_name]
    check_pins(case, source)
    root.mkdir(parents=True, exist_ok=True)
    name = f"{case_name}-maven.zip"
    release = case.get("release", case_name)
    release_url = f"https://github.com/CrabMods/modporter-dependencies/releases/download/{release}/"
    published = json.loads(small_response(release_url + "PROVENANCE.json"))["assets"][name]
    MAVEN_BUNDLES[case_name] = {"file": name, "release": release, "sha256": published["sha256"]}
    home = root / "actual-gradle-home"
    home.mkdir()
    inputs = root / "download"
    stage_maven_bundle(inputs, case_name)
    zip_path = inputs / "maven-bundles" / case_name / name
    with ZipFile(zip_path) as bundle:
        expected = json.loads(bundle.read("SHA256SUMS.json"))
    check_required(case, expected)
    result = run_gradle(gradle, source, home, root / "real-project.log", project_tasks(root.resolve() / "online-build", case))
    cache = home / "caches/modules-2/files-2.1"
    captured = mvn_files(cache) if any(cache.glob("*/*/*/*/*")) else {}
    observed = {
        name: sha256(data).hexdigest()
        for name, data in captured.items()
    }
    game = {name: data for name, data in captured.items() if name.startswith(GAME_MAVEN_PREFIXES)}
    observed = {name: value for name, value in observed.items() if name not in game}
    gaps = {name: value for name, value in observed.items() if expected.get(name) != value}
    offline_result = None
    if not result and not gaps:
        hashes = {name: value for name, value in expected.items() if name.startswith("maven/")}
        offline_result = replay_candidate(zip_path, hashes, game, root, gradle, source,
                                          project_tasks(root.resolve() / "offline-build", case, offline=True),
                                          home / "caches/minecraft")
    report = {
        "case": case_name, "project": case["project"], "gradle": case["gradle"],
        "tasks": list(PROJECT_TASKS), "exit_code": result, "offline_replay_exit_code": offline_result,
        "covered": len(observed) - len(gaps),
        "additional_maven_files": gaps, "official_game_files": sorted(game),
    }
    (root / "PROJECT-COVERAGE.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Actual project {case_name}: Gradle exit {result}, {len(gaps)} additional Maven files, "
          f"{len(game)} upstream game files")
    if result or gaps or offline_result != 0:
        raise ValueError("Actual project is not covered by this bundle; see PROJECT-COVERAGE.json and real-project.log")


def file_hash(path):
    with path.open("rb") as file:
        return file_digest(file, "sha256").hexdigest()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("plan", "build", "publish", "verify-project"))
    parser.add_argument("--case", default="all")
    parser.add_argument("--source", type=Path)
    parser.add_argument("--directory", type=Path)
    parser.add_argument("--gradle", default="gradle")
    parser.add_argument("--repository")
    parser.add_argument("--ref")
    args = parser.parse_args()
    if args.action == "plan":
        names = ([name for name, case in CASES.items() if case.get("project_closure")]
                 if args.case == "project-closures" else CASES if args.case == "all" else [args.case])
        print(json.dumps([{"case": name, "java": CASES[name]["java"], "gradle": CASES[name]["gradle"],
                           "repository": CASES[name].get("project", {}).get("repository", ""),
                           "ref": CASES[name].get("project", {}).get("ref", ""),
                           "project_closure": CASES[name].get("project_closure", False)}
                          for name in names]))
    elif args.action == "build":
        make_bundle(args.case, args.source, args.directory.resolve(), args.gradle)
    elif args.action == "verify-project":
        verify_project(args.case, args.source, args.directory, args.gradle)
    else:
        publish(args.case, args.directory, args.repository, args.ref)


if __name__ == "__main__":
    main()

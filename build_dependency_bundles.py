"""Build and mechanically verify the Maven closure of a pinned project toolchain."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import sha1, sha256
import json
import os
from pathlib import Path
import shutil
import subprocess
from urllib.error import URLError
from urllib.request import build_opener
from zipfile import ZipFile

from dependency_intake import coordinate_path, github, render_verification_files, upstream_checksum, verify_readback
from mirror_upstream import MirrorRedirects, open_upstream, receive, small_response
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


def make_bundle(case_name, source, root, gradle):
    case = CASES[case_name]
    check_pins(case, source)
    root.mkdir(parents=True, exist_ok=True)
    fixture = root / "fixture"
    online_cache = root / "download-home"
    compile_status = "not-run"
    project_tasks = [
        "--init-script", str(ROOT / "prefetch-project.init.gradle"),
        f"-Dmodporter.prefetch.buildRoot={root / 'real-build'}",
    ]
    if case.get("project_closure"):
        if run_gradle(gradle, source, online_cache, root / "online.log",
                      ["prefetchModPorterDependencies", *project_tasks]):
            raise ValueError(f"Actual project dependency resolution failed for {case_name}")
        compiled = run_gradle(gradle, source, online_cache, root / "compile.log", ["compileJava", *project_tasks])
        compile_status = "success" if compiled == 0 else f"exit-{compiled}"
    else:
        write_fixture(fixture, case)
        if run_gradle(gradle, fixture, online_cache, root / "online.log", ["verifyDependencyInputs"]):
            raise ValueError(f"Online dependency resolution failed for {case_name}")
    resolved = mvn_files(online_cache / "caches/modules-2/files-2.1")
    blocked = ("maven/net/minecraft/", "maven/com/mojang/")
    entries = {name: data for name, data in resolved.items() if not name.startswith(blocked)}
    restricted = sorted(set(resolved) - set(entries))
    check_required(case, entries)

    local_maven = root / "repo"
    for relative, data in resolved.items():
        target = local_maven / relative.removeprefix("maven/")
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    offline = root / "offline-home"
    # Use a new build tree as well as an empty dependency cache.
    if case.get("project_closure"):
        # Preserve Gradle's repository provenance and the tool's private
        # launcher metadata. Only verified Maven files are released below.
        shutil.copytree(online_cache / "caches", offline / "caches",
                        ignore=shutil.ignore_patterns("*.lock", "gc.properties", "journal-1"))
        replay = source
        tasks = ["prefetchModPorterDependencies", *project_tasks]
    else:
        write_init(offline / "init.d" / "bundle.gradle", "official", "official",
                   plugin_repositories=[local_maven.resolve().as_uri()])
        replay = root / "offline-fixture"
        write_fixture(replay, case)
        tasks = ["verifyDependencyInputs"]
    if run_gradle(gradle, replay, offline, root / "offline.log", tasks, offline=True):
        raise ValueError(f"Released Maven layout did not resolve offline for {case_name}")

    with ThreadPoolExecutor(max_workers=12) as pool:
        records = dict(pool.map(verify_origin, sorted(entries.items())))
    for item in case.get("sources", ()):
        relative = f'sources/{item["filename"]}'
        file = root / relative
        proof = receive(item["url"], file)
        entries[relative] = file.read_bytes()
        records[relative] = proof
    notices = (ROOT / "LICENSE").read_bytes()
    entries["licenses/Apache-2.0.txt"] = notices
    entries["licenses/component-licenses.json"] = (json.dumps(license_inventory(entries), indent=2) + "\n").encode()
    receipt = {
        "case": case_name, "project": case.get("project"), "gradle": case["gradle"], "java": case["java"],
        "required_maven_files": case["required"], "verified_offline_fresh_cache": True,
        "actual_project_compilation": compile_status, "maven_files": len(records),
    }
    if case.get("project_closure"):
        receipt["official_game_files_kept_in_the_runner"] = restricted
        receipt["offline_resolution_source"] = "captured original repository metadata and authorized runner cache"
    entries["COVERAGE.json"] = (json.dumps(receipt, indent=2) + "\n").encode()
    manifest = {name: sha256(data).hexdigest() for name, data in sorted(entries.items())}
    entries["SHA256SUMS.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
    output = root / f"{case_name}-maven.zip"
    write_bundle(output, entries)
    asset = {
        "sha256": sha256(output.read_bytes()).hexdigest(), "evidence": "generated-maven-bundle",
        "components": records, "coverage": receipt,
    }
    render_verification_files(case_name, {output.name: asset["sha256"]}, {output.name: asset}, root)
    print(json.dumps(receipt, indent=2))


def publish(case_name, folder, repository, ref):
    assets = json.loads((folder / "PROVENANCE.json").read_text(encoding="utf-8"))
    if assets["release"] != case_name:
        raise ValueError("Artifact receipt is from a different coverage case")
    name = f"{case_name}-maven.zip"
    file = folder / name
    expected = assets["assets"][name]["sha256"]
    actual = file_hash(file)
    if actual != expected:
        raise ValueError(f"Bundle checksum mismatch {file}")
    with ZipFile(file) as archive:
        receipt = json.loads(archive.read("COVERAGE.json"))
        if receipt["case"] != case_name or not receipt["verified_offline_fresh_cache"]:
            raise ValueError("No offline proof for the expected dependency case")
        check_required(CASES[case_name], archive.namelist())
    verification = render_verification_files(case_name, {name: actual}, assets["assets"], folder)
    existing = subprocess.run(["gh", "api", f"repos/{repository}/releases/tags/{case_name}"],
                              capture_output=True, encoding="utf-8")
    if existing.returncode and "HTTP 404" in existing.stderr:
        github("release", "create", case_name, str(file), *[str(path) for path in verification.values()],
               "--repo", repository, "--title", case_name, "--latest=false",
               "--notes", f"Verified exact toolchain inputs from an empty Gradle cache using the package's Maven layout."
                          f"\n\nProducer workflow commit: {ref}.\n\n"
                          "The coverage receipt identifies the source pins, exact Gradle version, and checks performed.")
    else:
        existing.check_returncode()
    verify_readback(repository, case_name, {name: actual, **{n: file_hash(p) for n, p in verification.items()}})


def verify_project(case_name, source, root, gradle):
    case = CASES[case_name]
    check_pins(case, source)
    root.mkdir(parents=True, exist_ok=True)
    name = f"{case_name}-maven.zip"
    release = f"https://github.com/CrabMods/modporter-dependencies/releases/download/{case_name}/"
    published = json.loads(small_response(release + "PROVENANCE.json"))["assets"][name]
    MAVEN_BUNDLES[case_name] = {"file": name, "release": case_name, "sha256": published["sha256"]}
    home = root / "actual-gradle-home"
    inputs = root / "download"
    local = stage_maven_bundle(inputs, case_name)
    write_init(home / "init.d" / "coverage-replay.gradle", "official", "official", plugin_repositories=[local])

    archive = inputs / "maven-bundles" / case_name / name
    with ZipFile(archive) as bundle:
        expected = json.loads(bundle.read("SHA256SUMS.json"))
    check_required(case, expected)
    tasks = [
        "prefetchModPorterDependencies", "compileJava",
        "--init-script", str(ROOT / "prefetch-project.init.gradle"),
        f"-Dmodporter.prefetch.buildRoot={root / 'build'}",
    ]
    result = run_gradle(gradle, source, home, root / "real-project.log", tasks)
    cache = home / "caches/modules-2/files-2.1"
    captured = mvn_files(cache) if any(cache.glob("*/*/*/*/*")) else {}
    observed = {
        name: sha256(data).hexdigest()
        for name, data in captured.items()
    }
    game = {name: value for name, value in observed.items()
            if name.startswith(("maven/com/mojang/", "maven/net/minecraft/"))}
    gaps = {name: value for name, value in observed.items() if name not in game and expected.get(name) != value}
    report = {
        "case": case_name, "project": case["project"], "gradle": case["gradle"],
        "tasks": ["prefetchModPorterDependencies", "compileJava"], "exit_code": result,
        "covered": len(observed) - len(gaps) - len(game),
        "additional_maven_files": gaps, "official_game_files": sorted(game),
    }
    (root / "PROJECT-COVERAGE.json").write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(f"Actual project {case_name}: Gradle exit {result}, {len(gaps)} additional Maven files, "
          f"{len(game)} upstream game files")
    if result or gaps:
        raise ValueError("Actual project is not covered by this bundle; see PROJECT-COVERAGE.json and real-project.log")


def file_hash(path):
    from hashlib import file_digest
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
                           "ref": CASES[name].get("project", {}).get("ref", "")}
                          for name in names]))
    elif args.action == "build":
        make_bundle(args.case, args.source, args.directory, args.gradle)
    elif args.action == "verify-project":
        verify_project(args.case, args.source, args.directory, args.gradle)
    else:
        publish(args.case, args.directory, args.repository, args.ref)


if __name__ == "__main__":
    main()

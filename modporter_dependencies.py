"""Prepare verified build inputs for ModPorter and the projects it migrates."""

import argparse
import hashlib
from http.client import HTTPException
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
from tempfile import NamedTemporaryFile
from urllib.parse import urljoin, urlsplit
from urllib.request import urlopen
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parent
ARCHIVES = json.loads((ROOT / "archives.json").read_text(encoding="utf-8"))
MAVEN_BUNDLES_PATH = ROOT / "maven-bundles.json"
MAVEN_BUNDLES = json.loads(MAVEN_BUNDLES_PATH.read_text(encoding="utf-8")) if MAVEN_BUNDLES_PATH.exists() else {}
PIPELINES = {
    manifest.parent.name: manifest for manifest in sorted((ROOT / "pipelines").glob("*/pipeline.json"))
}
CRABMODS_GRADLE_RELEASE = (
    "https://github.com/CrabMods/modporter-dependencies/releases/download/gradle-distributions-v1/"
)
CRABMODS_RELEASES = "https://github.com/CrabMods/modporter-dependencies/releases/download/"
MOJANG_MAVEN = "https://libraries.minecraft.net/"
CRABMODS_GRADLE_ARCHIVES = {
    "gradle-8.14.4-bin.zip",
    "gradle-9.2.0-bin.zip",
    "gradle-9.2.1-bin.zip",
}
GRADLE_SOURCES = (
    "https://downloads.gradle.org/distributions/",
    "https://services.gradle.org/distributions/",
    "https://repo.huaweicloud.com/gradle/",
)
FORGE_SOURCES = (
    "https://maven.minecraftforge.net/",
    "https://bmclapi2.bangbang93.com/maven/",
)
CENTRAL = {
    "official": "https://repo.maven.apache.org/maven2/",
    "google": "https://maven-central.storage-download.googleapis.com/maven2/",
}
PLUGIN_PORTAL = {
    "official": "https://plugins.gradle.org/m2/",
    "aliyun": "https://maven.aliyun.com/repository/gradle-plugin/",
}
MARKER = (
    "org/jetbrains/kotlin/jvm/org.jetbrains.kotlin.jvm.gradle.plugin/1.9.22/"
    "org.jetbrains.kotlin.jvm.gradle.plugin-1.9.22.pom"
)
IMPLEMENTATION_POM = (
    "org/jetbrains/kotlin/kotlin-gradle-plugin/1.9.22/kotlin-gradle-plugin-1.9.22.pom"
)


def sha256(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def valid_archive(path, expected):
    return path.is_file() and sha256(path) == expected


def install_file(destination, write, expected=None):
    destination.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=destination.parent, delete=False) as temporary:
        staged = Path(temporary.name)
        try:
            with temporary:
                write(temporary)
            if expected and not valid_archive(staged, expected):
                raise ValueError(f"Expected SHA-256 {expected}, got {sha256(staged)}")
            staged.replace(destination)
        finally:
            staged.unlink(missing_ok=True)


def fetch(name, directory, additional_source=None, wrapper_url=None, wrapper_hash=None):
    if name in ARCHIVES["forge"]:
        entry = ARCHIVES["forge"][name]
        expected, path = entry["sha256"], entry["maven_path"]
        sources = [urljoin(base, path) for base in FORGE_SOURCES]
    elif name in ARCHIVES["gradle"] or (wrapper_url and wrapper_hash):
        expected = ARCHIVES["gradle"].get(name, wrapper_hash)
        if wrapper_hash and wrapper_hash.lower() != expected:
            raise ValueError(f"{name}: wrapper SHA-256 disagrees with the pinned download")
        sources = [urljoin(base, name) for base in GRADLE_SOURCES]
        if wrapper_url and urlsplit(wrapper_url).scheme == "https":
            sources.insert(0, wrapper_url)
        if name in CRABMODS_GRADLE_ARCHIVES:
            sources.insert(0, urljoin(CRABMODS_GRADLE_RELEASE, name))
        elif name in ARCHIVES["gradle"]:
            tag = "gradle-8.10.2" if name.startswith("gradle-8.10.2-") else "gradle-catalog-v2"
            sources.insert(0, urljoin(CRABMODS_RELEASES, f"{tag}/{name}"))
    else:
        raise ValueError(f"No verified archive for {name}. Pin its official SHA-256 first.")

    if release := ARCHIVES.get("request_releases", {}).get(name):
        sources.insert(0, urljoin(CRABMODS_RELEASES, f"{release}/{name}"))
    if additional_source:
        parsed = urlsplit(additional_source)
        if parsed.scheme != "https" or not parsed.hostname or parsed.username or parsed.query or parsed.fragment:
            raise ValueError("The archive base must be an HTTPS URL without credentials or query parameters")
        sources.insert(0, urljoin(additional_source.rstrip("/") + "/", name))

    destination = directory / name
    if valid_archive(destination, expected):
        print(f"Reused {name} (SHA-256 {expected})", flush=True)
        return destination, expected
    errors = []
    for url in dict.fromkeys(sources):
        def download(stream):
            with urlopen(url, timeout=25) as response:
                if urlsplit(response.url).scheme != "https":
                    raise ValueError("Download redirected outside HTTPS")
                shutil.copyfileobj(response, stream, length=1024 * 1024)

        try:
            install_file(destination, download, expected)
        except (OSError, ValueError, HTTPException) as error:
            errors.append(f"{url}: {error}")
        else:
            print(f"Verified {name} (SHA-256 {expected}) from {url}", flush=True)
            return destination, expected
    raise RuntimeError(f"Could not fetch {name}: " + "; ".join(errors))


def probe(base, path, expected):
    with urlopen(urljoin(base, path), timeout=8) as response:
        data = response.read(256 * 1024)
    return hashlib.sha256(data).hexdigest() == expected


def select_repository(sources, selection, probes):
    if selection != "auto":
        return sources[selection]
    for base in sources.values():
        try:
            if all(probe(base, path, digest) for path, digest in probes):
                return base
        except (OSError, HTTPException) as error:
            print(f"Probe unavailable at {base}: {error}", flush=True)
    contacted = ", ".join(sources.values())
    raise RuntimeError(f"Could not verify Maven metadata at {contacted}")


def write_init(destination, central, portal, route_repositories=(), plugin_repositories=()):
    try:
        central_url = select_repository(CENTRAL, central, (
            (MARKER, "09cb02587fbe5fbe0719ae022265f6ba0befe643de6e7698d6fd81c02440049f"),
            (IMPLEMENTATION_POM, "037ef9d2d4aea40f4929d82513583e493c0e05156e0da8b1d7f523bab8686f27"),
        ))
        portal_url = select_repository(PLUGIN_PORTAL, portal, (
            (MARKER, "1cb4ecb933c919b2fbfd765efca5fe4907a08712e8c9942c33a208b2b169b18c"),
        ))
    except RuntimeError:
        if not plugin_repositories:
            raise
        central_url = CENTRAL["official"]
        portal_url = PLUGIN_PORTAL["official"]
        print("Using verified local Maven bundles first; upstream Maven probes were unavailable.", flush=True)
    print(f"Maven Central: {central_url}\nGradle Plugin Portal: {portal_url}", flush=True)
    script = (ROOT / "repositories.init.gradle").read_text(encoding="utf-8")
    script = script.replace("@CENTRAL@", json.dumps(central_url)).replace("@PLUGIN_PORTAL@", json.dumps(portal_url))
    script = script.replace("@ROUTE_REPOSITORIES@", json.dumps(json.dumps(route_repositories)))
    script = script.replace("@PLUGIN_REPOSITORIES@", json.dumps(json.dumps(plugin_repositories)))
    install_file(destination, lambda stream: stream.write(script.encode()))


def stage_route_maven(directory, repositories):
    root = (directory / "maven").resolve()
    for repo in repositories:
        for name, expected in repo["files"].items():
            relative = PurePosixPath(name)
            if relative.is_absolute() or ".." in relative.parts or ":" in name or "\\" in name:
                raise ValueError(f"Invalid route Maven path: {name}")
            destination = root.joinpath(*relative.parts)
            if valid_archive(destination, expected):
                print(f"Reused Maven artifact {name}", flush=True)
                continue
            sources = [urljoin(repo["url"], name)]
            if repo.get("hosted_url"):
                sources.insert(0, urljoin(repo["hosted_url"], relative.name))
            errors = []
            for source in sources:
                if urlsplit(source).scheme != "https":
                    raise ValueError(f"Invalid route Maven URL: {source}")

                def download(stream):
                    with urlopen(source, timeout=25) as response:
                        if urlsplit(response.url).scheme != "https":
                            raise ValueError("Download redirected outside HTTPS")
                        shutil.copyfileobj(response, stream, length=256 * 1024)

                try:
                    install_file(destination, download, expected)
                except (OSError, ValueError, HTTPException) as error:
                    errors.append(f"{source}: {error}")
                else:
                    print(f"Verified Maven artifact {name} (SHA-256 {expected}) from {source}", flush=True)
                    break
            else:
                raise RuntimeError(f"Could not fetch Maven artifact {name}: " + "; ".join(errors))
    return [{"url": root.as_uri(), "modules": sorted({module for repo in repositories for module in repo["modules"]})}]


def stage_runner_maven(directory, repositories):
    if not repositories:
        return []
    for repo in repositories:
        if repo["url"] != MOJANG_MAVEN or "hosted_url" in repo:
            raise ValueError("Runner-local game dependencies must come from the official Mojang Maven repository")
    return stage_route_maven(directory, repositories)


def stage_maven_bundle(directory, bundle_name, shared_repository=None):
    bundle = MAVEN_BUNDLES[bundle_name]
    destination = (directory / "maven-bundles" / bundle_name).resolve()
    archive = destination / bundle["file"]
    if not valid_archive(archive, bundle["sha256"]):
        url = urljoin(CRABMODS_RELEASES, f"{bundle['release']}/{bundle['file']}")

        def download(stream):
            with urlopen(url, timeout=60) as response:
                if urlsplit(response.url).scheme != "https":
                    raise ValueError("Bundle download redirected outside HTTPS")
                shutil.copyfileobj(response, stream, length=1024 * 1024)

        install_file(archive, download, bundle["sha256"])
        print(f"Verified Maven bundle {bundle_name} from {url}", flush=True)
    with ZipFile(archive) as package:
        if case := bundle.get("coverage_case"):
            receipt = json.loads(package.read("COVERAGE.json"))
            if receipt.get("case") != case or receipt.get("verified_offline_fresh_cache") is not True:
                raise ValueError(f"Missing offline dependency coverage for {case}")
        manifest = json.loads(package.read("SHA256SUMS.json"))
        for name, expected in manifest.items():
            relative = PurePosixPath(name)
            if not relative.parts or relative.parts[0] != "maven":
                continue
            if ".." in relative.parts or ":" in name or "\\" in name:
                raise ValueError(f"Invalid Maven bundle path: {name}")
            path = (shared_repository or destination).joinpath(*relative.parts)
            if shared_repository and path.exists() and not valid_archive(path, expected):
                raise ValueError(f"Conflicting Maven bundle contents at {name} in {bundle_name}")
            if not valid_archive(path, expected):
                def extract(stream):
                    with package.open(name) as source:
                        shutil.copyfileobj(source, stream, length=256 * 1024)

                install_file(path, extract, expected)
    return ((shared_repository or destination) / "maven").as_uri()


def stage_maven_repository(directory, bundle_names):
    names = sorted(bundle_names)
    if len(names) < 2:
        return [stage_maven_bundle(directory, name) for name in names]
    pins = [MAVEN_BUNDLES[name]["sha256"] for name in names]
    key = hashlib.sha256("\n".join(pins).encode()).hexdigest()
    repository = (directory / "maven-bundles" / key).resolve()
    for name in names:
        stage_maven_bundle(directory, name, shared_repository=repository)
    return [(repository / "maven").as_uri()]


def wrapper_cache_key(url):
    number = int.from_bytes(hashlib.md5(url.encode("utf-8"), usedforsecurity=False).digest())
    digits = "0123456789abcdefghijklmnopqrstuvwxyz"
    result = ""
    while number:
        number, remainder = divmod(number, 36)
        result = digits[remainder] + result
    return result or "0"


def read_wrapper(wrapper):
    properties = {}
    for line in wrapper.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith(("#", "!")):
            continue
        key, delimiter, value = line.partition("=")
        if delimiter:
            properties[key.strip()] = value.strip().replace(r"\:", ":").replace(r"\/", "/")
    return properties


def stage_wrapper(wrapper, gradle_home, archive_cache, additional_source):
    properties = read_wrapper(wrapper)
    url = properties["distributionUrl"]
    name = PurePosixPath(urlsplit(url).path).name
    if not name.startswith("gradle-") or not name.endswith(("-bin.zip", "-all.zip")):
        raise ValueError(f"{wrapper}: unsupported Gradle distribution URL")
    wrapper_hash = properties.get("distributionSha256Sum", "").lower() or None
    if wrapper_hash and (len(wrapper_hash) != 64 or any(c not in "abcdef0123456789" for c in wrapper_hash)):
        raise ValueError(f"{wrapper}: invalid distributionSha256Sum")
    bases = {"GRADLE_USER_HOME": gradle_home, "PROJECT": wrapper.parents[2]}
    directory = bases[properties.get("zipStoreBase", "GRADLE_USER_HOME")] / properties.get(
        "zipStorePath", "wrapper/dists"
    )
    destination = directory / Path(name).stem / wrapper_cache_key(url) / name
    archive, expected = fetch(name, archive_cache, additional_source, url, wrapper_hash)
    if not valid_archive(destination, expected):
        def copy(stream):
            with archive.open("rb") as source:
                shutil.copyfileobj(source, stream, length=1024 * 1024)

        install_file(destination, copy, expected)
    print(f"Prepared {wrapper} -> {destination}", flush=True)


def tracked_wrappers(project):
    paths = subprocess.check_output(
        ["git", "-C", str(project), "ls-files", "-z", "--", "gradle/wrapper/gradle-wrapper.properties",
         ":(glob)**/gradle/wrapper/gradle-wrapper.properties"],
    )
    return [project / os.fsdecode(path) for path in paths.split(b"\0") if path]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    setup = commands.add_parser("prepare", help="Stage exact Gradle wrappers and configure Maven mirrors")
    lookup = setup.add_mutually_exclusive_group(required=True)
    lookup.add_argument("--project", type=Path, help="Git checkout containing the wrappers")
    lookup.add_argument("--wrapper", type=Path, action="append", help="Exact wrapper properties file")
    setup.add_argument("--gradle-home", type=Path, required=True)
    setup.add_argument("--archive-cache", type=Path)
    setup.add_argument("--inputs-dir", type=Path, help="Also fetch the selected pipeline's named inputs")
    archives = commands.add_parser("fetch", help="Download checksummed archives")
    archives.add_argument("--directory", type=Path, required=True)
    archives.add_argument("--all-catalogued", action="store_true", help="Fetch every Gradle and Forge archive in the catalog")
    archives.add_argument("archives", nargs="*")
    init = commands.add_parser("init", help="Resolve Maven endpoints and write the Gradle init script")
    init.add_argument("--output", type=Path, required=True)
    describe = commands.add_parser("describe", help="Display the manifest for a pipeline")
    for command in (setup, archives, init, describe):
        command.add_argument("--pipeline", choices=PIPELINES, required=command is describe)
    for command in (setup, archives, init):
        command.add_argument("--maven-bundle", choices=MAVEN_BUNDLES, action="append", default=[])
    for command in (setup, archives):
        command.add_argument("--archive-base", default=os.getenv("MODPORTER_ARCHIVE_BASE"))
    for command in (setup, init):
        command.add_argument("--central", choices=["auto", *CENTRAL], default="auto")
        command.add_argument("--portal", choices=["auto", *PLUGIN_PORTAL], default="auto")
    args = parser.parse_args()
    try:
        pipeline = json.loads(PIPELINES[args.pipeline].read_text(encoding="utf-8")) if args.pipeline else {}
        runner_maven = pipeline.get("runner_maven", ())
        if args.command == "describe":
            print(json.dumps(pipeline, indent=2))
            return
        bundle_names = dict.fromkeys([*pipeline.get("maven_bundles", ()), *args.maven_bundle])
        route_maven = [repo for repo in pipeline.get("maven", ()) if repo.get("fallback_for_bundle") not in bundle_names]
        if args.pipeline:
            print(f"Pipeline: {args.pipeline}", flush=True)
        if args.command == "fetch":
            available = sorted(ARCHIVES["gradle"].keys() | ARCHIVES["forge"].keys()) if args.all_catalogued else []
            names = dict.fromkeys([*available, *pipeline.get("archives", ()), *args.archives])
            if not names and not route_maven and not bundle_names:
                raise ValueError("Specify --all-catalogued, a pipeline, or one or more pinned archive names")
            for name in names:
                fetch(name, args.directory, args.archive_base)
            if route_maven:
                stage_route_maven(args.directory, route_maven)
            for bundle_name in bundle_names:
                stage_maven_bundle(args.directory, bundle_name)
        elif args.command == "init":
            inputs = args.output.parent / "modporter-inputs"
            local_maven = stage_runner_maven(args.output.parent / "modporter-game-inputs", runner_maven)
            if route_maven:
                local_maven.extend(stage_route_maven(inputs, route_maven))
            plugin_repos = stage_maven_repository(inputs, bundle_names)
            write_init(args.output, args.central, args.portal, local_maven, plugin_repos)
        else:
            wrappers = args.wrapper
            if args.project:
                selected = pipeline.get("wrappers")
                wrappers = [args.project / path for path in selected] if selected else tracked_wrappers(args.project)
            if not wrappers:
                raise ValueError("No tracked Gradle wrappers found. Specify --wrapper for a generated project.")
            gradle_home = args.gradle_home.resolve()
            archive_cache = args.archive_cache or gradle_home / "modporter-archives"
            for wrapper in wrappers:
                stage_wrapper(wrapper.resolve(), gradle_home, archive_cache, args.archive_base)
            if args.inputs_dir:
                if not args.pipeline:
                    raise ValueError("--inputs-dir requires --pipeline")
                for name in pipeline.get("archives", ()):
                    fetch(name, args.inputs_dir, args.archive_base)
            inputs = args.inputs_dir or gradle_home / "modporter-inputs"
            local_maven = stage_runner_maven(gradle_home / "modporter-game-inputs", runner_maven)
            if route_maven:
                local_maven.extend(stage_route_maven(inputs, route_maven))
            plugin_repos = stage_maven_repository(inputs, bundle_names)
            write_init(gradle_home / "init.d" / "modporter-dependencies.gradle",
                       args.central, args.portal, local_maven, plugin_repos)
    except (OSError, ValueError, KeyError, RuntimeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"ModPorter dependencies: {error}\n")


if __name__ == "__main__":
    main()

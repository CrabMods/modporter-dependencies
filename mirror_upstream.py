"""Mirror exact upstream releases inside the GitHub runner."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from functools import lru_cache
import hashlib
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from threading import Lock
from time import sleep
from urllib.error import HTTPError
from urllib.parse import quote, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener
from xml.etree import ElementTree
from zipfile import ZipFile, ZipInfo

from dependency_intake import (
    github, maven_request, render_verification_files,
    upstream_checksum, verify_readback,
)
from modporter_dependencies import ROOT, sha256

CATALOG = json.loads((ROOT / "upstream-mirror-sources.json").read_text(encoding="utf-8"))
VERSION = re.compile(r"[0-9][0-9A-Za-z._+-]{0,87}")
STABLE = re.compile(r"[0-9]+(?:\.[0-9]+){1,3}(?:\+build\.[0-9]+)?")
FILENAME = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")
ALLOWED_HOSTS = {
    "api.github.com", "downloads.gradle.org", "services.gradle.org", "github.com",
    "release-assets.githubusercontent.com", "objects.githubusercontent.com", "raw.githubusercontent.com", "codeload.github.com",
    "maven.fabricmc.net", "plugins.gradle.org", "plugins-artifacts.gradle.org", "maven.minecraftforge.net",
    "files.minecraftforge.net", "maven.neoforged.net", "repo.maven.apache.org", "repo.openmods.info",
    "maven.blamejared.com",
}
MAX_ASSET_BYTES = 1_900_000_000
FORGEGRADLE_SOURCE_LOCK = Lock()
FORGEGRADLE_3_HEAD = "cd440ffd8d70b5a74bf9070c07364e2910273d88"
FORGEGRADLE_3_TAG = "52f4e4767a62cec453ee80c02135c1ad92b8fc23"


class MirrorRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        check_url(new_url)
        return super().redirect_request(request, fp, code, msg, headers, new_url)


def check_url(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.hostname not in ALLOWED_HOSTS or parsed.username or parsed.password:
        raise ValueError(f"Unsupported upstream endpoint {url}")


def small_response(url):
    with open_upstream(url, 30) as response:
        data = response.read(4_000_001)
    if len(data) > 4_000_000:
        raise ValueError(f"Upstream metadata exceeds the size limit: {url}")
    return data


def open_upstream(url, timeout):
    check_url(url)
    opener = build_opener(MirrorRedirects())
    for attempt in range(4):
        try:
            return opener.open(maven_request(url), timeout=timeout)
        except HTTPError as error:
            if error.code not in {429, 502, 503, 504} or attempt == 3:
                raise
            retry_after = error.headers.get("Retry-After", "")
            delay = min(120, int(retry_after)) if retry_after.isdecimal() else 10 * (2**attempt)
            error.close()
            print(f"Retrying upstream HTTP {error.code} in {delay}s: {url}", flush=True)
            sleep(delay)


def exact_version(value):
    if not VERSION.fullmatch(value) or "SNAPSHOT" in value.upper() or ".." in value:
        raise ValueError(f"Expected a published exact version: {value}")
    return value


def coordinate_root(module):
    return module["origin"].rstrip("/") + "/" + module["group"].replace(".", "/") + "/" + module["module"]


def published_versions(tool, games):
    entry = CATALOG[tool]
    if entry.get("kind") == "gradle":
        values = json.loads(small_response(entry["versions_url"]))
        return sorted({v["version"] for v in values
                       if STABLE.fullmatch(v["version"]) and not v.get("snapshot") and not v.get("broken")},
                      key=version_key)
    document = ElementTree.fromstring(small_response(coordinate_root(entry["primary"]) + "/maven-metadata.xml"))
    values = [part.text for part in document.findall("./versioning/versions/version") if part.text]
    match = entry.get("history_match")
    if match:
        if not games:
            raise ValueError(f"Give the Minecraft versions to include in {tool} history")
        if match == "game-suffix":
            values = [v for v in values if any(v.endswith("+" + game) for game in games)]
        elif match == "mapping-build":
            values = [v for v in values if any(v.startswith(game + "+build.") for game in games)]
        elif match == "game-version":
            values = [v for v in values if v in games]
    elif tool == "forge-userdev":
        raise ValueError("Select exact Forge versions for the userdev downloads")
    else:
        values = [v for v in values if STABLE.fullmatch(v)]
    return sorted(set(values), key=version_key)


def version_key(value):
    return tuple((0, int(part)) if part.isdigit() else (1, part)
                 for part in re.split(r"(\d+)", value) if part)


def plan(tool, selection, games):
    if tool not in CATALOG:
        raise ValueError(f"Unknown upstream tool {tool}")
    history = selection == "history"
    batch = selection.startswith("batch:")
    values = published_versions(tool, games) if history else selection.removeprefix("batch:").split(",")
    versions = sorted({exact_version(v.strip()) for v in values if v.strip()}, key=version_key)
    if not versions:
        raise ValueError(f"No upstream releases matched {tool}")
    if tool == "gradle" and history:
        catalog = json.loads((ROOT / "dependency-release-plans.json").read_text(encoding="utf-8"))
        mirrored = {asset for release in catalog.values() for asset in release}
        versions = [v for v in versions if not {f"gradle-{v}-bin.zip", f"gradle-{v}-all.zip"} <= mirrored]
    group_size = {"gradle": 5, "kotlin-gradle-plugin": 6, "fabric-api": 6}.get(tool, 24) if batch else (
        {"gradle": 5, "kotlin-gradle-plugin": 6}.get(tool, 24) if history else 1
    )
    groups = [versions[i:i + group_size] for i in range(0, len(versions), group_size)]
    if len(groups) > 256:
        raise ValueError("Selection exceeds the GitHub Actions matrix size; narrow the version list")
    return [{"tool": tool, "versions": ",".join(group), "release": release_tag(tool, group)}
            for group in groups]


def safe_version(version):
    if version == version.lower() and re.fullmatch(r"[0-9a-z.-]+", version):
        return version
    label = version.lower().replace("+", "-").replace("_", "-")
    return label + "-" + hashlib.sha256(version.encode()).hexdigest()[:8]


def release_tag(tool, versions):
    prefix = f"upstream-{tool}-"
    if len(versions) == 1:
        return prefix + safe_version(versions[0])
    payload = ",".join(versions)
    history = hashlib.sha256(payload.encode()).hexdigest()[:10]
    return prefix + "history-" + safe_version(versions[0]) + "-" + history


def receive(url, target, expected=None, required=True):
    check_url(url)
    opener = build_opener(MirrorRedirects())
    digest = hashlib.sha256()
    legacy = hashlib.sha1(usedforsecurity=False)
    total = 0
    try:
        response = open_upstream(url, 45)
    except HTTPError as error:
        if error.code == 404 and not required:
            return None
        raise
    target.parent.mkdir(parents=True, exist_ok=True)
    with response, target.open("wb") as output:
        for data in iter(lambda: response.read(1024 * 1024), b""):
            total += len(data)
            if total > MAX_ASSET_BYTES:
                raise ValueError(f"Upstream asset exceeds the GitHub attachment limit: {url}")
            digest.update(data)
            legacy.update(data)
            output.write(data)
    actual = digest.hexdigest()
    if expected and actual != expected:
        raise ValueError(f"Artifact does not match its pinned SHA-256: {url}")
    evidence = upstream_checksum(opener, url, actual, legacy.hexdigest())
    return {"sha256": actual, "upstream_url": url, **evidence}


@lru_cache(maxsize=1)
def forgegradle_3_source_catalog():
    # Git runs only in the temporary GitHub runner. The published build uses
    # exactly the tag and offset from grgit.describe(longDescr: true, tags: true).
    with TemporaryDirectory(prefix="forgegradle-source-graph-") as directory:
        command = ["git", "-C", directory]
        subprocess.run([*command, "init", "--quiet"], check=True)
        subprocess.run([*command, "fetch", "--quiet", "--tags",
                        "https://github.com/MinecraftForge/ForgeGradle.git", FORGEGRADLE_3_HEAD],
                       check=True, timeout=180)
        resolved_tag = subprocess.check_output([*command, "rev-parse", "refs/tags/3.0^{commit}"], text=True).strip()
        if resolved_tag != FORGEGRADLE_3_TAG:
            raise ValueError("ForgeGradle's upstream 3.0 tag no longer matches the pinned source graph")
        commits = subprocess.check_output(
            [*command, "rev-list", "--first-parent", f"{FORGEGRADLE_3_TAG}..{FORGEGRADLE_3_HEAD}"],
            text=True,
        ).splitlines()
        descriptions = subprocess.check_output([*command, "describe", "--tags", "--long", *commits],
                                               text=True).splitlines()
        result = {}
        for commit, description in zip(commits, descriptions, strict=True):
            matched = re.fullmatch(r"3\.0-(\d+)-g([a-f0-9]+)", description)
            if not matched or not commit.startswith(matched.group(2)):
                continue
            build = subprocess.check_output([*command, "show", f"{commit}:build.gradle"], encoding="utf-8")
            if "grgit.describe(longDescr: true, tags: true)" in build and 'return "${tag}.${offset}"' in build:
                result[f"3.0.{matched.group(1)}"] = commit
        return result


def forgegradle_source(version, binary, folder):
    with ZipFile(binary) as jar:
        try:
            manifest = jar.read("META-INF/MANIFEST.MF").decode("utf-8")
        except KeyError:
            manifest = ""
    match = re.search(rf"^Implementation-Version: {re.escape(version)}-g?([a-f0-9]{{7,40}})\r?$",
                      manifest, re.MULTILINE)
    if match:
        revision = match.group(1)
        commit = json.loads(small_response(
            f"https://api.github.com/repos/MinecraftForge/ForgeGradle/commits/{revision}"
        ))["sha"]
        if not re.fullmatch(r"[a-f0-9]{40}", commit) or not commit.startswith(revision):
            raise ValueError(f"ForgeGradle source commit did not resolve exactly: {revision}")
        method = "upstream-binary-manifest"
    else:
        commit = None
        if version.startswith("3.0."):
            with FORGEGRADLE_SOURCE_LOCK:
                commit = forgegradle_3_source_catalog().get(version)
        if not commit:
            raise ValueError(f"ForgeGradle {version} has no traceable corresponding source")
        method = "upstream-git-describe"
    relative = f"sources/ForgeGradle-{version}-{commit}.zip"
    record = receive(f"https://codeload.github.com/MinecraftForge/ForgeGradle/zip/{commit}", folder / relative)
    return relative, {**record, "upstream_source_commit": commit, "source_version_method": method}


def verified_maven_version(tool, version, folder):
    entry = CATALOG[tool]
    records = {}
    visited = set()

    def module_files(module, version, primary=False):
        key = (module["group"], module["module"], version)
        if key in visited:
            return
        root = PurePosixPath(*module["group"].split("."), module["module"], version)
        base = coordinate_root(module) + "/" + quote(version, safe="+") + "/"
        stem = f'{module["module"]}-{version}'
        marker = module["module"].endswith(".gradle.plugin")

        def copy(filename, required=False):
            if not FILENAME.fullmatch(filename) or not filename.startswith(stem):
                raise ValueError(f"Unsupported Maven artifact filename: {filename}")
            path = (PurePosixPath("maven") / root / filename).as_posix()
            local = folder / path
            if path in records:
                return local
            proof = receive(base + quote(filename, safe="+"), local,
                            entry.get("pinned", {}).get(filename), required)
            if proof:
                records[path] = proof
                return local
            return None

        pom = copy(stem + ".pom", required=primary)
        if not pom:
            return
        visited.add(key)
        model = ElementTree.parse(pom)
        if marker:
            return
        module_metadata = copy(stem + ".module")
        variants = set()
        if module_metadata:
            meta = json.loads(module_metadata.read_bytes())
            for variant in meta.get("variants", []):
                for artifact in variant.get("files", []):
                    name = artifact["url"]
                    if FILENAME.fullmatch(name) and name.startswith(stem) and not name.endswith("-javadoc.jar"):
                        variants.add(name)
        if not entry.get("classifier_only"):
            variants.add(stem + ".jar")
        if primary:
            variants.update(stem + f"-{name}.jar" for name in entry.get("classifiers", []))
        variants.add(stem + "-sources.jar")
        for name in sorted(variants):
            if entry.get("classifier_only") and not name.endswith(
                ("-userdev.jar", "-userdev3.jar", "-sources.jar")
            ):
                continue
            copy(name)
        if primary and model.findtext("./{*}packaging") != "pom" and not any(
                path.startswith(f"maven/{root}/{stem}") and path.endswith(".jar")
                and not path.endswith("-sources.jar") for path in records):
            raise ValueError(f"Missing binary for {module['module']} {version}")
        if primary and entry.get("requires_sources") and f"maven/{root}/{stem}-sources.jar" not in records:
            if tool != "forge-gradle":
                raise ValueError(f"Missing corresponding upstream sources for {module['module']} {version}")
            path, evidence = forgegradle_source(version, folder / "maven" / root / (stem + ".jar"), folder)
            records[path] = evidence

        scope = entry.get("recursive_group")
        if scope:
            for dep in model.findall("./{*}dependencies/{*}dependency"):
                group = dep.findtext("./{*}groupId")
                if group != scope or dep.findtext("./{*}scope") == "test":
                    continue
                name = dep.findtext("./{*}artifactId")
                if not name or not FILENAME.fullmatch(name):
                    raise ValueError(f"Invalid Fabric API module in {pom}")
                raw = dep.findtext("./{*}version")
                fixed = version if raw in ("${project.version}", "${pom.version}") else raw or ""
                module_files({"group": group, "module": name, "origin": module["origin"]},
                             exact_version(fixed), primary=True)

    module_files(entry["primary"], version, primary=True)
    for module in entry.get("additional", ()):
        module_files(module, version)
    for marker in entry.get("markers", ()):
        candidates = (entry["primary"]["origin"],)
        if tool != "forge-gradle":
            candidates = tuple(dict.fromkeys((*candidates, "https://plugins.gradle.org/m2/")))
        for origin in candidates:
            path = f"maven/{marker.replace('.', '/')}/{marker}.gradle.plugin/{version}/{marker}.gradle.plugin-{version}.pom"
            module_files({"group": marker, "module": f"{marker}.gradle.plugin", "origin": origin}, version)
            if path in records:
                break
    return records


def write_maven_zip(output, directory, tool, versions):
    combined = {}
    unavailable = {}
    covered = []
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {pool.submit(verified_maven_version, tool, version, directory / f"version-{n}"): (n, version)
                   for n, version in enumerate(versions)}
        for future in as_completed(futures):
            n, version = futures[future]
            try:
                result = future.result()
            except (OSError, ValueError) as error:
                if len(versions) == 1:
                    raise
                unavailable[version] = str(error)
                print(f"Unavailable {tool} {version}: {error}", flush=True)
                continue
            covered.append(version)
            for path, provenance in result.items():
                file = directory / f"version-{n}" / path
                if path in combined and combined[path][1]["sha256"] != provenance["sha256"]:
                    raise ValueError(f"Conflicting bytes for Maven artifact {path}")
                combined[path] = (file, provenance)
    if not combined:
        raise ValueError(f"No verified Maven files for {tool}: {unavailable}")
    license_spec = CATALOG[tool]["license"]
    license = directory / "LICENSE"
    license_proof = receive(license_spec["url"], license, license_spec["sha256"])
    combined["LICENSE"] = (license, license_proof)
    estimated = sum(path.stat().st_size for path, _ in combined.values())
    if estimated > MAX_ASSET_BYTES:
        raise ValueError("Maven bundle exceeds the attachment limit; request fewer versions")
    with ZipFile(output, "w") as archive:
        for name, (path, _) in sorted(combined.items()):
            with archive.open(ZipInfo(name), "w", force_zip64=True) as target, path.open("rb") as source:
                shutil.copyfileobj(source, target, length=1024 * 1024)
        payload = {name: proof["sha256"] for name, (_, proof) in sorted(combined.items())}
        archive.writestr(ZipInfo("SHA256SUMS.json"), json.dumps(payload, sort_keys=True) + "\n")
        archive.writestr(ZipInfo("VERSIONS.json"), json.dumps({"available": sorted(covered, key=version_key),
                                                             "unavailable": unavailable}, sort_keys=True) + "\n")
    proof = {output.name: {"sha256": sha256(output), "evidence": "generated-maven-bundle",
                           "components": {name: entry for name, (_, entry) in combined.items()},
                           "available_versions": sorted(covered, key=version_key), "unavailable_versions": unavailable}}
    if tool == "forge-userdev":
        for name, (path, entry) in combined.items():
            if name.endswith(("-userdev.jar", "-userdev3.jar")):
                shutil.copyfile(path, directory / path.name)
                proof[path.name] = entry
    return proof


def existing_release(repository, release):
    process = subprocess.run(["gh", "api", f"repos/{repository}/releases/tags/{release}"],
                             capture_output=True, encoding="utf-8")
    if process.returncode and "HTTP 404" in process.stderr:
        return None
    process.check_returncode()
    record = json.loads(process.stdout)
    url, assets = record["html_url"], {asset["name"]: asset["digest"] for asset in record["assets"]}
    if record["draft"]:
        raise ValueError(f"Existing release is still a draft: {url}")
    if "SHA256SUMS" not in assets or "PROVENANCE.json" not in assets:
        raise ValueError(f"Existing release lacks verification files: {url}")
    print(f"Reused {url}", flush=True)
    return url


def publish_mirror(tool, versions, release, repository, ref):
    versions = sorted({exact_version(v) for v in versions}, key=version_key)
    if tool not in CATALOG or release != release_tag(tool, versions):
        raise ValueError("Unexpected mirror release name")
    if existing_release(repository, release):
        return
    with TemporaryDirectory(prefix="modporter-upstream-") as work:
        directory = Path(work)
        proof = {}
        if tool == "gradle":
            for version in versions:
                for kind in ("bin", "all"):
                    name = f"gradle-{version}-{kind}.zip"
                    url = f"https://downloads.gradle.org/distributions/{name}"
                    record = receive(url, directory / name)
                    if record.get("upstream_checksum", {}).get("algorithm") != "sha256":
                        raise ValueError(f"Gradle did not publish SHA-256 for {name}")
                    proof[name] = record
        else:
            name = f"{release}-maven.zip"
            proof = write_maven_zip(directory / name, directory, tool, versions)
        for record in proof.values():
            record["mirror_workflow_commit"] = ref
        expected = {name: record["sha256"] for name, record in proof.items()}
        checksums = render_verification_files(release, expected, proof, directory)
        paths = [str(directory / name) for name in proof] + [str(path) for path in checksums.values()]
        notes = (f"Requested {tool} versions: {', '.join(versions)}.\n\n"
                 "Original files and upstream verification records. Maven ZIPs unpack into a local Maven repository."
                 f"\n\nMirror workflow commit: {ref}.")
        if tool != "gradle":
            available = proof[f"{release}-maven.zip"]["available_versions"]
            missing = proof[f"{release}-maven.zip"]["unavailable_versions"]
            notes += f"\n\nVerified versions: **{len(available)}/{len(versions)}**."
            if missing:
                notes += " The unavailable versions and errors are recorded in PROVENANCE.json."
        github("release", "create", release, *paths, "--repo", repository,
               "--title", f"{tool} {', '.join(versions) if len(versions) <= 4 else versions[0] + ' through ' + versions[-1]}",
               "--latest=false", "--notes", notes)
        expected.update({name: sha256(path) for name, path in checksums.items()})
        verify_readback(repository, release, expected)


def locate(tool, version, repository):
    version = exact_version(version)
    pages = json.loads(github("api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"))
    direct = release_tag(tool, [version])
    history = f"upstream-{tool}-history-"
    for release in (item for page in pages for item in page if not item["draft"]):
        tag = release["tag_name"]
        assets = {asset["name"]: asset for asset in release["assets"]}
        if not {"PROVENANCE.json", "SHA256SUMS"} <= assets.keys():
            continue
        if tool == "gradle":
            names = [f"gradle-{version}-{kind}.zip" for kind in ("bin", "all") if f"gradle-{version}-{kind}.zip" in assets]
        else:
            if tag != direct and not tag.startswith(history):
                continue
            if tag != direct:
                request = f"Requested {tool} versions: "
                declared = (release.get("body") or "").split("\n", 1)[0]
                if not declared.startswith(request) or version not in declared.removeprefix(request).rstrip(".").split(", "):
                    continue
            names = [name for name in assets if name.endswith("-maven.zip")]
        if not names:
            continue
        verification = json.loads(small_response(assets["PROVENANCE.json"]["browser_download_url"]))
        records = verification["assets"]
        if tool != "gradle":
            archive = records[names[0]]
            default_versions = [version] if tag == direct else []
            if version not in archive.get("available_versions", default_versions):
                continue
            if tool == "forge-userdev":
                names = [name for name in assets if name.endswith(("-userdev.jar", "-userdev3.jar"))] + names
        print(json.dumps({
            "release": release["html_url"], "version": version,
            "sha256sums": assets["SHA256SUMS"]["browser_download_url"],
            "provenance": assets["PROVENANCE.json"]["browser_download_url"],
            "assets": [{"file": name, "sha256": records[name]["sha256"],
                        "download": assets[name]["browser_download_url"]} for name in names],
        }, indent=2))
        return
    raise ValueError(f"No verified mirror for {tool} {version} in {repository}")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    subcommands = parser.add_subparsers(dest="command", required=True)
    select = subcommands.add_parser("plan")
    select.add_argument("--tool", choices=CATALOG, required=True)
    select.add_argument("--versions", required=True)
    select.add_argument("--games", default="")
    publish = subcommands.add_parser("publish")
    publish.add_argument("--tool", choices=CATALOG, required=True)
    publish.add_argument("--versions", required=True)
    publish.add_argument("--release", required=True)
    publish.add_argument("--repository", required=True)
    publish.add_argument("--source-ref", required=True)
    lookup = subcommands.add_parser("locate", help="Find a verified Release containing an exact version")
    lookup.add_argument("--tool", choices=CATALOG, required=True)
    lookup.add_argument("--version", required=True)
    lookup.add_argument("--repository", default="CrabMods/modporter-dependencies")
    args = parser.parse_args()
    if args.command == "plan":
        print(json.dumps(plan(args.tool, args.versions, [exact_version(g.strip()) for g in args.games.split(",") if g.strip()])))
    elif args.command == "locate":
        locate(args.tool, args.version, args.repository)
    else:
        publish_mirror(args.tool, args.versions.split(","), args.release, args.repository, args.source_ref)


if __name__ == "__main__":
    main()

"""Prefetch framework inputs into a private development cache and write a receipt."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
from hashlib import file_digest, new
from http.client import HTTPException
import json
from pathlib import Path, PurePosixPath
import re
import shutil
from urllib.parse import urlsplit
from urllib.request import Request, urlopen
from zipfile import ZipFile

from modporter_dependencies import ARCHIVES, FORGE_SOURCES, PIPELINES, ROOT, fetch as fetch_archive, install_file

MOJANG_MANIFEST = "https://piston-meta.mojang.com/mc/game/version_manifest_v2.json"
MOJANG_OBJECTS = "https://resources.download.minecraft.net/"
NEOFORGE = "https://maven.neoforged.net/releases/"
CENTRAL = "https://repo.maven.apache.org/maven2/"
MOJANG_LIBRARIES = "https://libraries.minecraft.net/"
PARCHMENT = "https://maven.parchmentmc.org/"
NEOFORGE_VERSIONS = ("21.1.214", "21.1.228", "21.1.230", "26.1.2.126")
DOWNLOAD_TIMEOUT = 25
SHA1 = re.compile(r"[a-fA-F0-9]{40}")
SHA256 = re.compile(r"[a-fA-F0-9]{64}")


def https_open(url):
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.username or parsed.password:
        raise ValueError(f"Expected a public HTTPS download URL: {url}")
    response = urlopen(Request(url, headers={"User-Agent": "CrabMods-ModPorter-Dependencies"}), timeout=DOWNLOAD_TIMEOUT)
    if urlsplit(response.url).scheme != "https":
        response.close()
        raise ValueError(f"Download redirected outside HTTPS: {url}")
    return response


def get_json(url):
    with https_open(url) as response:
        return json.load(response)


def digest(path, algorithm="sha256"):
    with path.open("rb") as stream:
        return file_digest(stream, lambda: new(algorithm, usedforsecurity=False)).hexdigest()


def cache_path(root, name):
    path = PurePosixPath(name)
    if path.is_absolute() or ".." in path.parts or "\\" in name or ":" in name or str(path) == ".":
        raise ValueError(f"Invalid cache path: {name}")
    return root.joinpath(*path.parts)


def fetch(root, name, urls, expected):
    allowed = tuple(value.lower() for value in ((expected,) if isinstance(expected, str) else expected))
    if not allowed or not (all(SHA1.fullmatch(value) for value in allowed)
                            or all(SHA256.fullmatch(value) for value in allowed)):
        raise ValueError(f"Invalid checksum for {name}")
    algorithm = "sha1" if len(allowed[0]) == 40 else "sha256"
    target = cache_path(root, name)
    actual = digest(target, algorithm) if target.is_file() else None
    if actual in allowed:
        return {"url": None, "source_candidates": urls,
                "checksum": f"{algorithm}:{actual}", "sha256": digest(target),
                "bytes": target.stat().st_size}

    failures = []
    # Validate SHA-1 before atomically installing legacy metadata and bytes.
    for url in dict.fromkeys(urls):
        def stream_bytes(stream):
            with https_open(url) as response:
                shutil.copyfileobj(response, stream, length=256 * 1024)
            stream.flush()
            if digest(Path(stream.name), algorithm) not in allowed:
                raise ValueError(f"Expected {algorithm} in {allowed}")

        try:
            install_file(target, stream_bytes)
        except (OSError, HTTPException, ValueError) as error:
            failures.append(f"{url}: {error}")
        else:
            return {"url": url, "checksum": f"{algorithm}:{digest(target, algorithm)}", "sha256": digest(target),
                    "bytes": target.stat().st_size}
    raise RuntimeError("; ".join(failures))


def mojang_inputs(root):
    # The version manifest links exact version JSON by SHA-1. The JSON and asset
    # index in turn pin game bytes, libraries, mappings, and content by hash.
    versions = set()
    for manifest in PIPELINES.values():
        pipeline = json.loads(manifest.read_text(encoding="utf-8"))
        versions.update(pipeline[key].split("@", 1)[1] for key in ("source", "via", "target") if key in pipeline)

    manifest = get_json(MOJANG_MANIFEST)
    available = {entry["id"]: entry for entry in manifest["versions"]}
    inputs = {}
    for version in sorted(versions):
        release = available[version]
        filename = f"local-runtime/versions/{version}/{version}.json"
        inputs[filename] = ([release["url"]], release["sha1"])
        fetch(root, filename, *inputs[filename])
        metadata = json.loads(cache_path(root, filename).read_text(encoding="utf-8"))
        for role, artifact in metadata["downloads"].items():
            suffix = PurePosixPath(urlsplit(artifact["url"]).path).suffix or ".bin"
            inputs[f"local-runtime/versions/{version}/{role}{suffix}"] = ([artifact["url"]], artifact["sha1"])

        for library in metadata["libraries"]:
            downloads = library.get("downloads", {})
            artifacts = list(downloads.get("classifiers", {}).values())
            if downloads.get("artifact"):
                artifacts.append(downloads["artifact"])
            for artifact in artifacts:
                inputs[f"local-runtime/libraries/{artifact['path']}"] = ([artifact["url"]], artifact["sha1"])

        index = metadata["assetIndex"]
        path = f"local-runtime/assets/indexes/{index['id']}.json"
        inputs[path] = ([index["url"]], index["sha1"])
        fetch(root, path, *inputs[path])
        for asset in json.loads(cache_path(root, path).read_text(encoding="utf-8"))["objects"].values():
            checksum = asset["hash"]
            relative = f"{checksum[:2]}/{checksum}"
            inputs[f"local-runtime/assets/objects/{relative}"] = ([MOJANG_OBJECTS + relative], checksum)
        print(f"Indexed Minecraft {version}, {len(inputs)} deduplicated files so far", flush=True)
    return inputs


def java_inputs():
    pins = json.loads((ROOT / "toolchains.json").read_text(encoding="utf-8"))
    return {path: ([pin["url"]], pin["sha256"]) for path, pin in pins.items()}


def coordinate_path(coordinate):
    gav, _, extension = coordinate.partition("@")
    parts = gav.split(":")
    if len(parts) not in (3, 4) or not all(re.fullmatch(r"[A-Za-z0-9._+\-]+", value) for value in parts):
        raise ValueError(f"Invalid Maven coordinate: {coordinate}")
    group, name, version, *classifier = parts
    filename = "-".join((name, version, *classifier))
    return f"{group.replace('.', '/')}/{name}/{version}/{filename}.{extension or 'jar'}"


def checksum_for(urls):
    failures = []
    for url in urls:
        for suffix, valid in ((".sha256", SHA256), (".sha1", SHA1)):
            try:
                with https_open(url + suffix) as response:
                    text = response.read(500).decode("ascii").split()
                if text and valid.fullmatch(text[0]):
                    return text[0]
            except (OSError, HTTPException, ValueError) as error:
                failures.append(f"{url}{suffix}: {error}")
    raise RuntimeError("; ".join(failures))


def maven(root, relative, bases, expected=None):
    urls = [base.rstrip("/") + "/" + relative for base in bases]
    return fetch(root, f"maven-platform/{relative}", urls, expected or checksum_for(urls))


def library_bases(coordinate):
    if coordinate.startswith(("net.minecraftforge:", "net.minecraftforge.gradle:", "de.oceanlabs.mcp:", "cpw.mods:")):
        return (*FORGE_SOURCES, NEOFORGE, CENTRAL, MOJANG_LIBRARIES)
    if coordinate.startswith(("net.neoforged:", "net.neoforged.")):
        return (NEOFORGE, CENTRAL)
    if coordinate.startswith("org.parchmentmc."):
        return (NEOFORGE, PARCHMENT)
    return (CENTRAL, MOJANG_LIBRARIES, *FORGE_SOURCES, NEOFORGE)


def installer_inputs(installer, root, inputs):
    with ZipFile(installer) as archive:
        profile = json.load(archive.open("install_profile.json"))
        members = set(archive.namelist())
        runtime = json.load(archive.open("version.json")) if "version.json" in members else profile.get("versionInfo", {})
        legacy = profile.get("install", {})
        libraries = profile.get("libraries", []) + runtime.get("libraries", [])
        for spec in libraries:
            coordinate = spec["name"]
            artifact = spec.get("downloads", {}).get("artifact") or {}
            relative = artifact.get("path") or coordinate_path(coordinate)
            embedded = f"maven/{relative}"
            if coordinate == legacy.get("path"):
                embedded = legacy.get("filePath", embedded)
            if embedded in members:
                data = archive.read(embedded)
                path = cache_path(root, f"maven-platform/{relative}")
                expected = artifact.get("sha1")
                if expected and new("sha1", data, usedforsecurity=False).hexdigest() != expected:
                    raise ValueError(f"{installer.name} embedded checksum mismatch for {relative}")
                install_file(path, lambda stream: stream.write(data))
                inputs[relative] = (root, relative, (), digest(path))
                continue
            bases = list(library_bases(coordinate))
            explicit = artifact.get("url")
            if explicit and explicit.endswith(relative):
                bases.insert(0, explicit.removesuffix(relative).replace("http://", "https://", 1))
            if spec.get("url"):
                bases.insert(0, spec["url"].replace("http://", "https://", 1))
            expected = artifact.get("sha1") or spec.get("checksums")
            if relative not in inputs or inputs[relative][2]:
                inputs[relative] = (root, relative, tuple(dict.fromkeys(bases)), expected)


def stage_loader_input(root, relative, bases, expected):
    if not bases:
        path = cache_path(root, f"maven-platform/{relative}")
        if digest(path) != expected:
            raise ValueError(f"Embedded artifact changed: {relative}")
        return {"url": "installer-embedded", "checksum": f"sha256:{expected}", "sha256": expected,
                "bytes": path.stat().st_size}
    return maven(root, relative, bases, expected)


def loader_inputs(root):
    inputs = {}
    forge_installers = sorted(name for name in ARCHIVES["forge"] if name.endswith("-installer.jar"))
    for name in forge_installers:
        installer, _ = fetch_archive(name, root)
        installer_inputs(installer, root, inputs)
        version = name.removeprefix("forge-").removesuffix("-installer.jar")
        userdev = "userdev3" if version.startswith("1.12.2-") else "userdev"
        base = f"net.minecraftforge:forge:{version}"
        coordinates = [f"{base}:{userdev}", f"{base}:universal"]
        if not version.startswith(("1.7.10-", "1.8.9-", "1.12.2-")):
            coordinates.append(f"{base}@pom")
        for coordinate in coordinates:
            relative = coordinate_path(coordinate)
            inputs[relative] = (root, relative, FORGE_SOURCES, None)

    for version in NEOFORGE_VERSIONS:
        base = f"net.neoforged:neoforge:{version}"
        relative = coordinate_path(f"{base}:installer")
        result = maven(root, relative, (NEOFORGE,))
        installer_inputs(cache_path(root, f"maven-platform/{relative}"), root, inputs)
        inputs[relative] = (root, relative, (NEOFORGE,), result["sha256"])
        for coordinate in (f"{base}@pom", f"{base}@module", f"{base}:universal", f"{base}:userdev"):
            relative = coordinate_path(coordinate)
            inputs[relative] = (root, relative, (NEOFORGE,), None)

    for coordinate in (
        "de.oceanlabs.mcp:mcp_stable:12-1.7.10@zip",
        "de.oceanlabs.mcp:mcp_stable:20-1.8.8@zip",
        "de.oceanlabs.mcp:mcp_snapshot:20171003-1.12@zip",
        "net.neoforged:moddev-gradle:2.0.148",
    ):
        path = coordinate_path(coordinate)
        inputs[path] = (root, path, library_bases(coordinate), None)
    return inputs


def userdev_inputs(root):
    coordinates = {
        "org.parchmentmc.data:parchment-1.20.1:2023.07.30@zip",
        "org.parchmentmc.data:parchment-1.20.1:2023.09.03@zip",
        "org.parchmentmc.data:parchment-1.21.1:2024.11.17@zip",
    }
    maven_root = root / "maven-platform"
    for path in sorted(maven_root.rglob("*userdev*.jar")):
        with ZipFile(path) as archive:
            if "config.json" not in archive.namelist():
                continue  # Forge 1.7.10 and 1.8.9 embed mapping/input metadata.
            config = json.load(archive.open("config.json"))
        for key in ("mcp", "sources", "universal"):
            if config.get(key):
                coordinates.add(config[key])
        for key in ("libraries", "modules", "testLibraries"):
            coordinates.update(config.get(key, []))
        for key in ("binpatcher", "processor"):
            if config.get(key, {}).get("version"):
                coordinates.add(config[key]["version"])
    # Forge 1.12.2's pinned installer uses the legacydev 0.2.3 release line.
    coordinates.discard("net.minecraftforge:legacydev:0.2.3.+:fatjar")
    coordinates.add("net.minecraftforge:legacydev:0.2.3.1:fatjar")
    cached = json.loads((root / "loaders-receipt.json").read_text(encoding="utf-8"))["files"]
    inputs = {}
    for coordinate in sorted(coordinates):
        relative = coordinate_path(coordinate)
        if relative in cached:
            inputs[relative] = (root, relative, (), cached[relative]["sha256"])
        else:
            inputs[relative] = (root, relative, library_bases(coordinate), None)
    return inputs


def mapping_tool_inputs(root):
    coordinates = set()
    for group in ("de/oceanlabs/mcp/mcp_config", "net/neoforged/neoform"):
        for path in sorted((root / "maven-platform" / group).glob("*/*.zip")):
            with ZipFile(path) as archive:
                config = json.load(archive.open("config.json"))
            for function in config.get("functions", {}).values():
                if function.get("version"):
                    coordinates.add(function["version"])
            for libraries in config.get("libraries", {}).values():
                coordinates.update(libraries)
    return {
        coordinate_path(coord): (root, coordinate_path(coord), library_bases(coord), None)
        for coord in sorted(coordinates)
    }


def forgegradle_inputs(root):
    relative = "net/minecraftforge/gradle/ForgeGradle"
    inputs = {}
    versions = {
        "1.2-SNAPSHOT": "1.2-20150805.153118-302",
        "2.1-SNAPSHOT": "2.1-20170803.194436-36",
        "3.0.197": "3.0.197",
        "6.0.54": "6.0.54",
    }
    for version, filename_version in versions.items():
        for extension in ("pom", "jar"):
            path = f"{relative}/{version}/ForgeGradle-{filename_version}.{extension}"
            inputs[path] = (root, path, FORGE_SOURCES, None)
    return inputs

def run_layer(root, layer, tasks, worker, jobs):
    files, errors = {}, {}
    with ThreadPoolExecutor(max_workers=jobs) as pool:
        pending = {pool.submit(worker, *args): name for name, args in tasks.items()}
        for index, completed in enumerate(as_completed(pending), 1):
            name = pending[completed]
            try:
                files[name] = completed.result()
            except (OSError, HTTPException, RuntimeError, ValueError, KeyError) as error:
                errors[name] = str(error)
            if index % 500 == 0:
                print(f"{layer}: {index}/{len(pending)} checked, {len(errors)} missing", flush=True)
    receipt = {"layer": layer, "files": dict(sorted(files.items())), "errors": dict(sorted(errors.items()))}
    path = root / f"{layer}-receipt.json"
    data = json.dumps(receipt, indent=2).encode() + b"\n"
    install_file(path, lambda stream: stream.write(data))
    print(f"{layer}: {len(files)}/{len(pending)} verified, {len(errors)} missing; {path}", flush=True)
    for name, error in list(errors.items())[:10]:
        print(f"Missing {name}: {error}", flush=True)
    return not errors


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path)
    parser.add_argument("layer", choices=("minecraft", "java", "loaders"))
    parser.add_argument("--jobs", type=int, default=24)
    args = parser.parse_args()
    if not 1 <= args.jobs <= 40:
        parser.error("--jobs must be between 1 and 40")
    root = args.directory.resolve()
    if args.layer == "loaders":
        installers_ok = run_layer(root, "loaders", loader_inputs(root), stage_loader_input, args.jobs)
        userdev_ok = run_layer(root, "userdev", userdev_inputs(root), stage_loader_input, args.jobs)
        tools = mapping_tool_inputs(root) | forgegradle_inputs(root)
        tools_ok = run_layer(root, "mapping-tools", tools, stage_loader_input, args.jobs)
        return 0 if installers_ok and userdev_ok and tools_ok else 1
    inputs = mojang_inputs(root) if args.layer == "minecraft" else java_inputs()
    tasks = {path: (root, path, urls, checksum) for path, (urls, checksum) in inputs.items()}
    return 0 if run_layer(root, args.layer, tasks, fetch, args.jobs) else 1


if __name__ == "__main__":
    raise SystemExit(main())

"""Publish exact, checksummed upstream files recorded in the dependency queue."""

import argparse
from collections import defaultdict
from hashlib import sha256 as hash_bytes
import json
from pathlib import Path, PurePosixPath
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import unquote, urlsplit
from xml.etree import ElementTree
from zipfile import ZipFile, ZipInfo, is_zipfile

from build_dependency_bundles import GAME_MAVEN_PREFIXES, MOJANG_META
from check_dependency_requests import REPOSITORY, audit, maven_member, read_provenance, read_requests, release_assets
from dependency_intake import ORIGINS, github, render_verification_files, upload_missing, verify_readback
from mirror_upstream import MAX_ASSET_BYTES, exact_version, receive
from modporter_dependencies import ARCHIVES, MAVEN_BUNDLES_PATH, PIPELINES, ROOT, install_file, sha256
from pack_maven_bundle import license_inventory

JEI_MAVEN = "https://maven.blamejared.com/"
JEI_LICENSE = "https://raw.githubusercontent.com/mezz/JustEnoughItems/ee04bd04840c94932077d8a1cea1f9f46d1d6745/LICENSE.txt"
JEI_LICENSE_SHA256 = "108c93a97f3011c196b8226f5019a9c09ade318fe3a802be2f7f5ddb2c3a0d04"


def json_bytes(value, *, sort_keys=True):
    return (json.dumps(value, indent=2, sort_keys=sort_keys) + "\n").encode()


def source(item):
    url = item["url"]
    parsed = urlsplit(url)
    if parsed.scheme != "https" or parsed.query or parsed.fragment or parsed.netloc != parsed.hostname:
        raise ValueError("Use an official HTTPS download URL without credentials, a port, a query, or a fragment")
    if "coordinate" in item:
        coordinate = item["coordinate"]
        exact_version(coordinate.split("@", 1)[0].split(":")[2])
        member = maven_member(coordinate)
        if member.startswith(GAME_MAVEN_PREFIXES):
            raise ValueError("Minecraft game inputs belong in the official runner-local cache")
        relative = member.removeprefix("maven/")
        allowed = [base + relative for base in ORIGINS.values()]
        if relative.startswith("net/neoforged/minecraft-dependencies/") and relative.endswith((".module", ".pom")):
            allowed.append(MOJANG_META + relative)
        if relative.startswith("mezz/jei/"):
            allowed.append(JEI_MAVEN + relative)
        expected = item.get("sha256")
    else:
        member = item["asset"]
        if member in ARCHIVES["gradle"]:
            expected = ARCHIVES["gradle"][member]
            allowed = [base + member for base in ("https://downloads.gradle.org/distributions/",
                                                 "https://services.gradle.org/distributions/")]
        elif member in ARCHIVES["forge"]:
            pin = ARCHIVES["forge"][member]
            expected = pin["sha256"]
            allowed = ["https://maven.minecraftforge.net/" + pin["maven_path"]]
        else:
            raise ValueError("Standalone downloads must be pinned Gradle or Forge archives; use coordinates for Maven files")
        if item.get("sha256", expected) != expected:
            raise ValueError("Requested SHA-256 differs from the checked-in archive hash")
    if unquote(url) not in allowed:
        raise ValueError("Download URL does not match this exact file at a configured upstream")
    return member, expected


def prepare(item, directory):
    member, expected = source(item)
    file = directory / member
    proof = receive(item["url"], file, expected)
    if not expected and proof.get("evidence") != "upstream-published-checksum":
        raise ValueError("The upstream has no checksum sidecar; add the independently verified sha256 to this entry")
    if expected:
        proof["requested_sha256"] = expected
    extension = file.suffix
    if extension in {".jar", ".zip"} and not is_zipfile(file):
        raise ValueError("The downloaded file is not a valid JAR or ZIP")
    if extension == ".pom" and ElementTree.parse(file).getroot().tag.rsplit("}", 1)[-1] != "project":
        raise ValueError("The downloaded file is not a Maven POM")
    if extension in {".module", ".json"}:
        json.loads(file.read_bytes())
    return member, file, proof


def package(request, files, work):
    fingerprint = {name: proof for name, (_, proof) in sorted(files.items())}
    suffix = hash_bytes(json_bytes(fingerprint)).hexdigest()[:16]
    tag = f"requested-{request['id'][:60]}-{suffix}"
    assets = {name: file for name, (file, _) in files.items() if not name.startswith("maven/")}
    provenance = {name: fingerprint[name] for name in assets}
    maven = {name: (file, proof) for name, (file, proof) in files.items() if name.startswith("maven/")}
    if maven:
        if sum(file.stat().st_size for file, _ in maven.values()) > MAX_ASSET_BYTES:
            raise ValueError("The Maven bundle exceeds the Release asset size limit")
        name = f"{tag}-maven.zip"
        archive = work / name
        components = {path: proof for path, (_, proof) in maven.items()}
        with ZipFile(archive, "w") as target:
            for path, (file, _) in sorted(maven.items()):
                with target.open(ZipInfo(path), "w", force_zip64=True) as output, file.open("rb") as stream:
                    shutil.copyfileobj(stream, output, length=1024 * 1024)
            target.writestr(ZipInfo("SHA256SUMS.json"), json_bytes({path: proof["sha256"] for path, (_, proof) in maven.items()}))
            poms = {path: file.read_bytes() for path, (file, _) in maven.items() if path.endswith(".pom")}
            target.writestr(ZipInfo("licenses/component-licenses.json"), json_bytes(license_inventory(poms)))
            if any(path.startswith("maven/mezz/jei/") for path in maven):
                path = "licenses/JEI-LICENSE.txt"
                notice = work / path
                components[path] = receive(JEI_LICENSE, notice, JEI_LICENSE_SHA256)
                target.writestr(ZipInfo(path), notice.read_bytes())
        assets[name] = archive
        provenance[name] = {"sha256": sha256(archive), "evidence": "generated-maven-bundle",
                            "components": components}
    return tag, assets, provenance


def release(tagspec, assets, provenance, directory, ref):
    expected = {name: record["sha256"] for name, record in provenance.items()}
    verification = render_verification_files(tagspec, expected, provenance, directory)
    expected.update({name: sha256(file) for name, file in verification.items()})
    view = ["release", "view", tagspec, "--repo", REPOSITORY, "--json", "isDraft,assets"]
    result = subprocess.run(["gh", *view], capture_output=True, encoding="utf-8")
    if result.returncode:
        if "release not found" not in result.stderr.lower() and "http 404" not in result.stderr.lower():
            result.check_returncode()
        github("release", "create", tagspec, "--repo", REPOSITORY, "--target", ref, "--draft", "--latest=false",
               "--title", tagspec, "--notes", "Original upstream dependency files. See SHA256SUMS and PROVENANCE.json.")
        current = json.loads(github(*view))
    else:
        current = json.loads(result.stdout)
    if current["isDraft"]:
        digests = {asset["name"]: asset["digest"] for asset in current["assets"]}
        upload_missing(tagspec, REPOSITORY, digests, {**assets, **verification}, expected)
        digests = {asset["name"]: asset["digest"] for asset in json.loads(github(*view))["assets"]}
        if digests != {name: f"sha256:{digest}" for name, digest in expected.items()}:
            raise ValueError(f"Draft asset readback failed: {tagspec}")
        github("release", "edit", tagspec, "--repo", REPOSITORY, "--draft=false", "--latest=false")
    verify_readback(REPOSITORY, tagspec, expected)


def pipeline_digests(manifest, bundles, releases):
    digests = defaultdict(set)
    for route in manifest.get("maven", ()):
        for relative, digest in route["files"].items():
            digests[f"maven/{relative}"].add(digest)
    for key in manifest.get("maven_bundles", ()):
        pin = bundles[key]
        tag, asset = pin["release"], pin["file"]
        records = releases.get(tag, {})
        if records.get(asset) != pin["sha256"]:
            raise ValueError(f"Cannot verify the pipeline's existing bundle {key}")
        _, provenance, error = read_provenance(tag, records)
        if error:
            raise ValueError(f"Cannot verify the pipeline's existing bundle {key}: {error}")
        bundle = provenance.get(asset, {})
        if bundle.get("sha256") != pin["sha256"]:
            raise ValueError(f"Existing provenance disagrees with the bundle SHA-256 for {key}")
        for member, file in bundle.get("components", {}).items():
            digests[member].add(file["sha256"])
    return digests


def register(tag, provenance, pipeline, bundles, archives):
    for name, record in provenance.items():
        if record["evidence"] == "generated-maven-bundle":
            bundles[tag] = {"release": tag, "file": name, "sha256": record["sha256"]}
            names = pipeline.setdefault("maven_bundles", [])
            if tag not in names:
                names.append(tag)
        else:
            archives.setdefault("request_releases", {})[name] = tag
            names = pipeline.setdefault("archives", [])
            if name not in names:
                names.append(name)


def run(requests, work, ref):
    selected = [dict(request, files=[item for item in request["files"] if "url" in item])
                for request in requests if any("url" in item for item in request["files"])]
    if not selected:
        return []
    published = release_assets(REPOSITORY) if ref else {}
    if ref:
        _, verification = audit(selected, published, work)
    else:
        verification = [{"files": [{"state": "pending"} for _ in request["files"]]} for request in selected]
    bundle_config = json.loads(MAVEN_BUNDLES_PATH.read_bytes())
    archive_config = json.loads((ROOT / "archives.json").read_bytes())
    pipelines = {}
    reports = []
    for request, status in zip(selected, verification, strict=True):
        path = work / request["id"]
        path.mkdir()
        key = request.get("pipeline")
        if key and key not in pipelines:
            pipelines[key] = json.loads(PIPELINES[key].read_bytes())
        pipeline = pipelines.get(key)
        files, errors = {}, []
        ready = [result["state"] == "ready" for result in status["files"]]
        pins = pipeline_digests(pipeline, bundle_config, published) if ref and pipeline is not None and not all(ready) else {}
        for number, (item, satisfied) in enumerate(zip(request["files"], ready, strict=True)):
            if satisfied:
                continue
            try:
                name, file, proof = prepare(item, path / f"input-{number}")
                if pins.get(name, set()) - {proof["sha256"]}:
                    raise ValueError("The pipeline already pins different bytes at this Maven path")
                if name in files and files[name][1]["sha256"] != proof["sha256"]:
                    raise ValueError("This request lists different bytes for the same file")
                files[name] = (file, proof)
            except (OSError, ValueError, ElementTree.ParseError) as error:
                errors.append({"file": item, "error": str(error)})
        report = {"id": request["id"], "errors": errors, "files": {name: proof for name, (_, proof) in files.items()}}
        if files:
            tag, assets, provenance = package(request, files, path)
            report["release"] = tag
            if ref:
                release(tag, assets, provenance, path, ref)
                published = release_assets(REPOSITORY)
                if pipeline is not None:
                    register(tag, provenance, pipeline, bundle_config, archive_config)
                    for destination, value in ((MAVEN_BUNDLES_PATH, bundle_config),
                                               (ROOT / "archives.json", archive_config), (PIPELINES[key], pipeline)):
                        if json.loads(destination.read_bytes()) != value:
                            install_file(destination, lambda stream: stream.write(json_bytes(value, sort_keys=False)))
        reports.append(report)
    return reports


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, default=ROOT / "dependency-requests.json")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--publish-ref", help="Publish and pin files for this workflow commit; omit to verify without writes")
    args = parser.parse_args()
    if args.publish_ref and not re.fullmatch(r"[a-f0-9]{40}", args.publish_ref):
        parser.error("--publish-ref must be the workflow's full commit SHA")
    with TemporaryDirectory(prefix="modporter-request-publication-") as directory:
        reports = run(read_requests(args.queue), Path(directory), args.publish_ref)
    args.report.write_bytes(json_bytes({"requests": reports}))
    for report in reports:
        print(f"{report['id']}: {len(report['files'])} file(s) prepared, {len(report['errors'])} blocked")
        for error in report["errors"]:
            print(json.dumps(error))


if __name__ == "__main__":
    main()

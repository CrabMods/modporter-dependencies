"""Verify queued dependency files against the shared GitHub Releases."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from hashlib import file_digest, sha256
import json
import os
from pathlib import Path, PurePosixPath
import shutil
import subprocess
from tempfile import TemporaryDirectory
from urllib.parse import quote, urlsplit
from zipfile import BadZipFile, ZipFile

from dependency_intake import ASSET, RELEASE, SHA256, VERIFICATION_ASSETS, coordinate_path, github, validate_provenance
from mirror_upstream import open_upstream, small_response
from modporter_dependencies import ARCHIVES, CRABMODS_RELEASES, MAVEN_BUNDLES, PIPELINES, ROOT, install_file, stage_runner_maven

REPOSITORY = urlsplit(CRABMODS_RELEASES).path.split("/releases/")[0].lstrip("/")


def maven_member(coordinate):
    relative = coordinate_path(coordinate)
    path = PurePosixPath(relative)
    if path.is_absolute() or path.as_posix() != relative or ".." in path.parts or not ASSET.fullmatch(path.name):
        raise ValueError(f"Invalid Maven coordinate {coordinate}")
    return f"maven/{relative}"


def read_requests(path):
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict) or set(data) != {"requests"} or not isinstance(data["requests"], list):
        raise ValueError("Expected an object with a requests array")
    identifiers = set()
    for request in data["requests"]:
        if (not isinstance(request, dict) or request.keys() - {"id", "pipeline", "note", "files"}
                or not isinstance(request.get("id"), str) or not RELEASE.fullmatch(request["id"])
                or not isinstance(request.get("files"), list) or not request["files"]):
            raise ValueError("Each request needs a lowercase id and a nonempty files array")
        identifier = request["id"]
        if identifier in identifiers:
            raise ValueError(f"Duplicate request id {identifier}")
        identifiers.add(identifier)
        if "pipeline" in request and (not isinstance(request["pipeline"], str) or request["pipeline"] not in PIPELINES):
            raise ValueError(f"Unknown pipeline in {identifier}")
        if "note" in request and not isinstance(request["note"], str):
            raise ValueError(f"Invalid note in {identifier}")
        for item in request["files"]:
            if (not isinstance(item, dict) or not all(isinstance(value, str) for value in item.values())
                    or item.keys() - {"coordinate", "asset", "release", "sha256", "url"}
                    or len({"coordinate", "asset"} & item.keys()) != 1):
                raise ValueError(f"Specify one exact coordinate or asset per file in {identifier}")
            if "url" in item and ("release" in item or not item["url"]):
                raise ValueError(f"Use url for an upstream download or release for an existing tag in {identifier}")
            if "coordinate" in item:
                maven_member(item["coordinate"])
            elif not ASSET.fullmatch(item["asset"]) or item["asset"] in VERIFICATION_ASSETS:
                raise ValueError(f"Invalid release asset in {identifier}")
            if "release" in item and not RELEASE.fullmatch(item["release"]):
                raise ValueError(f"Invalid release tag in {identifier}")
            if "sha256" in item and not SHA256.fullmatch(item["sha256"]):
                raise ValueError(f"Invalid SHA-256 in {identifier}")
    return data["requests"]


def asset_url(tag, name):
    return f"{CRABMODS_RELEASES}{quote(tag, safe='')}/{quote(name, safe='')}"


def release_assets(repository):
    pages = json.loads(github("api", "--paginate", "--slurp", f"repos/{repository}/releases?per_page=100"))
    return {
        release["tag_name"]: {asset["name"]: asset["digest"][7:] for asset in release["assets"]
                              if asset["state"] == "uploaded" and (asset.get("digest") or "").startswith("sha256:")
                              and SHA256.fullmatch(asset["digest"][7:])}
        for page in pages for release in page if not release["draft"]
    }


def candidates(item, pipeline, releases):
    """Yield public assets and the exact Maven member or direct file they must contain."""
    tags = [item["release"]] if "release" in item else releases
    if "asset" in item:
        name = item["asset"]
        if pipeline is not None:
            if name not in pipeline.get("archives", ()):
                return
            forge = ARCHIVES["forge"].get(name, {})
            pin = ARCHIVES["gradle"].get(name) or forge.get("sha256")
        else:
            pin = None
        for tag in tags:
            if (digest := releases.get(tag, {}).get(name)) and (pin is None or pin == digest):
                yield tag, name, digest, None
        return

    member = maven_member(item["coordinate"])
    if pipeline is not None:
        for key in pipeline.get("maven_bundles", ()):
            bundle = MAVEN_BUNDLES[key]
            tag, name, pin = bundle["release"], bundle["file"], bundle["sha256"]
            if tag in tags and releases.get(tag, {}).get(name) == pin:
                yield tag, name, pin, member
        for route in pipeline.get("maven", ()):
            hosted = route.get("hosted_url", "")
            pin = route["files"].get(member.removeprefix("maven/"))
            if pin and hosted.startswith(CRABMODS_RELEASES):
                tag, name = hosted.removeprefix(CRABMODS_RELEASES).rstrip("/"), PurePosixPath(member).name
                if tag in tags and releases.get(tag, {}).get(name) == pin:
                    yield tag, name, pin, None
        return
    for tag in tags:
        for name, digest in releases.get(tag, {}).items():
            if name.endswith("-maven.zip"):
                yield tag, name, digest, member


def read_provenance(tag, assets):
    if not VERIFICATION_ASSETS <= assets.keys():
        return tag, None, "Release verification files are missing"
    try:
        data = small_response(asset_url(tag, "PROVENANCE.json"))
        if sha256(data).hexdigest() != assets["PROVENANCE.json"]:
            raise ValueError("Published provenance SHA-256 differs from GitHub metadata")
        document = json.loads(data)
        if document["release"] != tag or not isinstance(document["assets"], dict):
            raise ValueError("Invalid provenance for this release")
        return tag, document["assets"], None
    except (OSError, ValueError, KeyError, TypeError) as error:
        return tag, None, str(error)


def audit(requests, releases, directory):
    pipelines = {name: json.loads(PIPELINES[name].read_text(encoding="utf-8"))
                 for name in {request["pipeline"] for request in requests if "pipeline" in request}}
    selections = [[list(candidates(item, pipelines.get(request.get("pipeline")), releases))
                   for item in request["files"]] for request in requests]
    tags = {candidate[0] for row in selections for choices in row for candidate in choices}
    with ThreadPoolExecutor(max_workers=8) as pool:
        provenance = {tag: (document, error) for tag, document, error in
                      pool.map(lambda tag: read_provenance(tag, releases[tag]), sorted(tags))}

    def verified_download(tag, name, digest):
        destination = directory / digest
        if not destination.exists():
            def download(stream):
                with open_upstream(asset_url(tag, name), 60) as response:
                    shutil.copyfileobj(response, stream, length=1024 * 1024)
            install_file(destination, download, digest)
        return destination

    def check(item, choices):
        errors = {}
        for tag, name, digest, member in choices:
            records, error = provenance[tag]
            if error:
                errors[tag] = error
                continue
            record = records.get(name, {})
            evidence = record.get("components", {}).get(member, {}) if member else record
            if record.get("sha256") != digest or not evidence:
                continue
            expected = evidence.get("sha256")
            if item.get("sha256", expected) != expected:
                continue
            try:
                validate_provenance(evidence)
                download = verified_download(tag, name, digest)
                if member:
                    with ZipFile(download) as archive:
                        if archive.namelist().count(member) != 1:
                            raise ValueError(f"Expected exactly one ZIP entry for {member}")
                        with archive.open(member) as stream:
                            if file_digest(stream, "sha256").hexdigest() != expected:
                                raise ValueError(f"Maven member SHA-256 mismatch: {member}")
                return {"request": item, "state": "ready", "release": tag,
                        "download": asset_url(tag, name), "member": member, "sha256": expected}
            except (OSError, ValueError, KeyError, TypeError, RuntimeError, BadZipFile) as error:
                errors[tag] = str(error)
        result = {"request": item, "state": "pending", "reason": "No matching verified public Release asset"}
        if errors:
            result["release_errors"] = errors
        return result

    def check_runner(item, pipeline_name):
        if not pipeline_name or "coordinate" not in item or "release" in item:
            return None
        member = maven_member(item["coordinate"]).removeprefix("maven/")
        repositories = pipelines[pipeline_name].get("runner_maven", ())
        for repo in repositories:
            if member not in repo["files"]:
                continue
            expected = repo["files"][member]
            upstream = repo["url"] + member
            try:
                if item.get("sha256", expected) != expected or item.get("url", upstream) != upstream:
                    raise ValueError("The request differs from the runner-local Maven pin")
                stage_runner_maven(directory / "runner-maven" / pipeline_name, repositories)
                return {"request": item, "state": "ready", "source": "runner-maven",
                        "upstream": upstream, "sha256": expected}
            except (OSError, ValueError, RuntimeError) as error:
                return {"request": item, "state": "pending", "source": "runner-maven", "reason": str(error)}
        return None

    pending, results = [], []
    for request, choices in zip(requests, selections, strict=True):
        files = [check_runner(item, request.get("pipeline")) or check(item, selected)
                 for item, selected in zip(request["files"], choices, strict=True)]
        ready = all(file["state"] == "ready" for file in files)
        results.append({"id": request["id"], "pipeline": request.get("pipeline"), "ready": ready, "files": files})
        if not ready:
            pending.append(request)
    return pending, results


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--queue", type=Path, default=ROOT / "dependency-requests.json")
    parser.add_argument("--report", type=Path, required=True)
    parser.add_argument("--apply", action="store_true", help="Remove satisfied entries from the local JSON")
    args = parser.parse_args()
    try:
        if args.queue.resolve() == args.report.resolve():
            raise ValueError("The verification report must be separate from the request queue")
        requests = read_requests(args.queue)
        with TemporaryDirectory(prefix="modporter-dependency-requests-") as work:
            pending, results = audit(requests, release_assets(REPOSITORY) if requests else {}, Path(work))
        changed = args.apply and len(pending) != len(requests)
        args.report.write_text(json.dumps({"requests": results}, indent=2) + "\n", encoding="utf-8")
        if changed:
            if read_requests(args.queue) != requests:
                raise ValueError("The dependency queue changed during the check; rerun against the latest JSON")
            contents = json.dumps({"requests": pending}, indent=2) + "\n"
            install_file(args.queue, lambda stream: stream.write(contents.encode()))
        if output := os.environ.get("GITHUB_OUTPUT"):
            with Path(output).open("a", encoding="utf-8") as stream:
                stream.write(f"changed={str(changed).lower()}\n")
        print(f"Verified {len(requests) - len(pending)} request(s); {len(pending)} pending.")
        for result in results:
            for file in result["files"]:
                if file["state"] == "pending":
                    print(f"{result['id']}: {json.dumps(file['request'], sort_keys=True)}")
        return int(bool(pending))
    except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as error:
        parser.exit(1, f"Dependency requests: {error}\n")


if __name__ == "__main__":
    raise SystemExit(main())

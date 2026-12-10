"""Fetch exact dependency candidates and prepare approved releases."""

import argparse
import hashlib
import json
from pathlib import Path
import re
import subprocess
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, build_opener

from modporter_dependencies import ROOT, valid_archive
from prefetch_platform import coordinate_path

ORIGINS = {
    "central": "https://repo.maven.apache.org/maven2/",
    "fabric": "https://maven.fabricmc.net/",
    "forge": "https://maven.minecraftforge.net/",
    "neoforge": "https://maven.neoforged.net/releases/",
    "openmods": "https://repo.openmods.info/artifactory/openmods/",
    "plugin-portal": "https://plugins.gradle.org/m2/",
}
REDIRECT_HOSTS = {urlsplit(url).hostname for url in ORIGINS.values()} | {"plugins-artifacts.gradle.org"}
SHA256 = re.compile(r"[0-9a-f]{64}")
RELEASE = re.compile(r"[a-z0-9][a-z0-9.-]*")
ASSET = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")


class DependencyRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, new_url):
        target = urlsplit(new_url)
        if (target.scheme != "https" or target.hostname not in REDIRECT_HOSTS
                or target.username or target.password):
            raise ValueError(f"Maven redirected to an unsupported host: {target.hostname}")
        return super().redirect_request(request, fp, code, msg, headers, new_url)


def request_coordinate(origin, coordinate, expected, output):
    if expected and not SHA256.fullmatch(expected):
        raise ValueError("Expected SHA-256 must be 64 lowercase hexadecimal characters")
    relative = coordinate_path(coordinate)
    if (relative.startswith("/") or relative.split(".")[-1] not in {"jar", "pom", "module", "zip"}
            or ".." in Path(relative).parts):
        raise ValueError(f"Unsupported Maven file: {relative}")
    url = urljoin(ORIGINS[origin], relative)
    checksum = hashlib.sha256()
    size = 0
    opener = build_opener(DependencyRedirects())
    with opener.open(url, timeout=35) as response:
        for chunk in iter(lambda: response.read(1024 * 1024), b""):
            checksum.update(chunk)
            size += len(chunk)
            if size > 256 * 1024**2:
                raise ValueError("Artifact exceeds the request workflow size limit")
    actual = checksum.hexdigest()
    if expected and expected != actual:
        raise ValueError(f"Expected {expected}; source returned {actual}")
    report = {"coordinate": coordinate, "source": url, "sha256": actual, "bytes": size}
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


def github(*args):
    return subprocess.check_output(["gh", *args], text=True).strip()


def publish(release, directory, repository, source_ref):
    catalog = json.loads((ROOT / "dependency-release-plans.json").read_text(encoding="utf-8"))
    if release not in catalog or not RELEASE.fullmatch(release):
        raise ValueError(f"Unknown dependency release {release}")
    assets = catalog[release]
    paths = {}
    for name, expected in assets.items():
        if not ASSET.fullmatch(name) or not SHA256.fullmatch(expected):
            raise ValueError(f"Invalid approved asset {name}")
        candidates = [path for path in directory.rglob(name) if path.is_file()]
        matched = next((path for path in candidates if valid_archive(path, expected)), None)
        if matched is None:
            raise ValueError(f"Missing or invalid approved asset {name} ({expected})")
        paths[name] = matched
    known = json.loads(github("release", "list", "--repo", repository, "--limit", "1000", "--json", "tagName"))
    if not any(row["tagName"] == release for row in known):
        github("release", "create", release, *[str(paths[name]) for name in assets],
               "--repo", repository, "--target", source_ref, "--title", release, "--latest=false",
               "--notes", "Exact dependency assets pinned by dependency-release-plans.json.")
    else:
        latest = json.loads(github("api", f"repos/{repository}/releases/tags/{release}"))
        current = {asset["name"]: asset["digest"] for asset in latest["assets"]}
        for name, expected in assets.items():
            if name in current and current[name] != f"sha256:{expected}":
                raise ValueError(f"Existing asset {name} differs from the approved SHA-256")
        missing = [str(paths[name]) for name in assets if name not in current]
        if missing:
            github("release", "upload", release, *missing, "--repo", repository)
    result = json.loads(github("api", f"repos/{repository}/releases/tags/{release}"))
    actual = {asset["name"]: asset["digest"] for asset in result["assets"]}
    if any(actual.get(name) != f"sha256:{value}" for name, value in assets.items()):
        raise ValueError(f"Release asset readback failed: {release}")
    print(result["html_url"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    request = commands.add_parser("request", help="Verify a Maven source and record a dependency candidate")
    request.add_argument("--origin", choices=ORIGINS, required=True)
    request.add_argument("--coordinate", required=True)
    request.add_argument("--sha256", default="")
    request.add_argument("--output", type=Path, required=True)
    uploaded = commands.add_parser("publish", help="Publish only the exact assets in a checked-in release plan")
    uploaded.add_argument("--release", required=True)
    uploaded.add_argument("--directory", type=Path, required=True)
    uploaded.add_argument("--repository", required=True)
    uploaded.add_argument("--source-ref", required=True)
    args = parser.parse_args()
    if args.command == "request":
        request_coordinate(args.origin, args.coordinate, args.sha256, args.output)
    else:
        publish(args.release, args.directory, args.repository, args.source_ref)


if __name__ == "__main__":
    main()

"""Fetch exact dependency candidates and prepare approved releases."""

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory
from urllib.error import URLError
from urllib.parse import urljoin, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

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
VERIFICATION_ASSETS = {"SHA256SUMS", "PROVENANCE.json"}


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
    legacy_checksum = hashlib.sha1(usedforsecurity=False)
    size = 0
    opener = build_opener(DependencyRedirects())
    with opener.open(maven_request(url), timeout=35) as response:
        for chunk in iter(lambda: response.read(1024 * 1024), b""):
            checksum.update(chunk)
            legacy_checksum.update(chunk)
            size += len(chunk)
            if size > 256 * 1024**2:
                raise ValueError("Artifact exceeds the request workflow size limit")
    actual = checksum.hexdigest()
    if expected and expected != actual:
        raise ValueError(f"Expected {expected}; source returned {actual}")
    report = {
        "coordinate": coordinate, "upstream_url": url, "sha256": actual, "bytes": size,
        **upstream_checksum(opener, url, actual, legacy_checksum.hexdigest()),
    }
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(report, indent=2))


def maven_request(url):
    return Request(url, headers={"User-Agent": "Gradle/8.8", "Accept": "*/*"})


def upstream_checksum(opener, url, sha256, sha1):
    for algorithm, actual in (("sha256", sha256), ("sha1", sha1)):
        checksum_url = f"{url}.{algorithm}"
        try:
            with opener.open(maven_request(checksum_url), timeout=10) as response:
                fields = response.read(512).decode("ascii").split()
        except (URLError, TimeoutError, UnicodeError):
            continue
        if not fields or not re.fullmatch(fr"[a-fA-F0-9]{{{len(actual)}}}", fields[0]):
            continue
        if fields[0].lower() != actual:
            raise ValueError(f"Artifact failed the upstream {algorithm.upper()} check at {checksum_url}")
        return {"evidence": "upstream-published-checksum",
                "upstream_checksum": {"algorithm": algorithm, "value": actual, "url": checksum_url}}
    return {"evidence": "matched-upstream-download"}


def github(*args):
    return subprocess.check_output(["gh", *args], encoding="utf-8").strip()


def release_plan(release):
    catalog = json.loads((ROOT / "dependency-release-plans.json").read_text(encoding="utf-8"))
    if release not in catalog or not RELEASE.fullmatch(release):
        raise ValueError(f"Unknown dependency release {release}")
    assets = catalog[release]
    if not assets:
        raise ValueError(f"No approved assets for {release}")
    for name, expected in assets.items():
        if name in VERIFICATION_ASSETS or not ASSET.fullmatch(name) or not SHA256.fullmatch(expected):
            raise ValueError(f"Invalid approved asset {name}")
    return assets


def validate_provenance(record):
    evidence = record.get("evidence")
    digest = record.get("sha256", "")
    if not SHA256.fullmatch(digest):
        raise ValueError("Invalid SHA-256 in release provenance")
    if evidence == "generated-maven-bundle":
        if not record.get("components"):
            raise ValueError("A generated Maven bundle needs component provenance")
        for component in record["components"].values():
            validate_provenance(component)
        return
    if urlsplit(record.get("upstream_url", "")).scheme != "https":
        raise ValueError("Release provenance needs its HTTPS upstream artifact URL")
    if evidence == "matched-upstream-download":
        return
    checksum = record.get("upstream_checksum", {})
    algorithm = checksum.get("algorithm")
    value = checksum.get("value", "")
    patterns = {"sha256": SHA256, "sha1": re.compile(r"[0-9a-f]{40}")}
    if (evidence != "upstream-published-checksum" or algorithm not in patterns
            or not patterns[algorithm].fullmatch(value)
            or urlsplit(checksum.get("url", "")).scheme != "https"
            or (algorithm == "sha256" and value != digest)):
        raise ValueError("Invalid upstream checksum provenance")


def verification_files(release, assets, directory):
    ledger = json.loads((ROOT / "release-provenance.json").read_text(encoding="utf-8"))
    return render_verification_files(release, assets, ledger.get(release, {}), directory)


def render_verification_files(release, assets, evidence, directory):
    if set(evidence) != set(assets):
        raise ValueError(f"Provenance file set differs from approved assets in {release}")
    for name, record in evidence.items():
        if record.get("sha256") != assets[name]:
            raise ValueError(f"Provenance checksum does not match approved {name}")
        validate_provenance(record)
    checksums = directory / "SHA256SUMS"
    checksums.write_bytes("".join(f"{sha}  {name}\n" for name, sha in sorted(assets.items())).encode())
    provenance = directory / "PROVENANCE.json"
    manifest = {"schema": 1, "release": release, "assets": evidence}
    provenance.write_bytes((json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode())
    return {file.name: file for file in (checksums, provenance)}


def release_readback(repository, release):
    result = json.loads(github("api", f"repos/{repository}/releases/tags/{release}"))
    return result["html_url"], {asset["name"]: asset["digest"] for asset in result["assets"]}


def upload_missing(release, repository, current, files, expected):
    for name in files.keys() & current.keys():
        if current[name] != f"sha256:{expected[name]}":
            raise ValueError(f"Existing asset {name} differs from the approved SHA-256")
    missing = [str(path) for name, path in files.items() if name not in current]
    if missing:
        github("release", "upload", release, *missing, "--repo", repository)


def verify_readback(repository, release, expected):
    url, assets = release_readback(repository, release)
    if any(assets.get(name) != f"sha256:{value}" for name, value in expected.items()):
        raise ValueError(f"Release asset readback failed: {release}")
    print(url)


def publish(release, directory, repository, source_ref):
    assets = release_plan(release)
    paths = {}
    for name, expected in assets.items():
        direct = directory / name
        candidates = [direct] if direct.is_file() else (path for path in directory.rglob(name) if path.is_file())
        matched = next((path for path in candidates if valid_archive(path, expected)), None)
        if matched is None:
            raise ValueError(f"Missing or invalid approved asset {name} ({expected})")
        paths[name] = matched
    known = json.loads(github("release", "list", "--repo", repository, "--limit", "1000", "--json", "tagName"))
    with TemporaryDirectory() as temp:
        verification = verification_files(release, assets, Path(temp))
        tagged = {**paths, **verification}
        checksums = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in verification.items()}
        expected_assets = {**assets, **checksums}
        if not any(row["tagName"] == release for row in known):
            target = [] if os.environ.get("GITHUB_ACTIONS") == "true" else ["--target", source_ref]
            github("release", "create", release, *[str(path) for path in tagged.values()],
                   "--repo", repository, *target, "--title", release, "--latest=false",
                   "--notes", f"Verify asset bytes with SHA256SUMS. The upstream evidence is in PROVENANCE.json.\n\nRelease workflow commit: {source_ref}.")
        else:
            _, current = release_readback(repository, release)
            upload_missing(release, repository, current, tagged, expected_assets)
        verify_readback(repository, release, expected_assets)


def backfill(release, repository):
    assets = release_plan(release)
    _, current = release_readback(repository, release)
    if any(current.get(name) != f"sha256:{digest}" for name, digest in assets.items()):
        raise ValueError(f"Existing assets differ from the approved release {release}")
    with TemporaryDirectory() as temp:
        verification = verification_files(release, assets, Path(temp))
        checksums = {name: hashlib.sha256(path.read_bytes()).hexdigest() for name, path in verification.items()}
        upload_missing(release, repository, current, verification, checksums)
        verify_readback(repository, release, {**assets, **checksums})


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
    fill = commands.add_parser("backfill", help="Attach verification files to matching published releases")
    fill.add_argument("--repository", required=True)
    fill.add_argument("releases", nargs="+")
    args = parser.parse_args()
    if args.command == "request":
        request_coordinate(args.origin, args.coordinate, args.sha256, args.output)
    elif args.command == "publish":
        publish(args.release, args.directory, args.repository, args.source_ref)
    else:
        for release in args.releases:
            backfill(release, args.repository)


if __name__ == "__main__":
    main()

"""Package a resolved Gradle fixture's Maven files with their checksums and notices."""

import argparse
from hashlib import sha1, sha256
import json
from pathlib import Path, PurePosixPath
from tempfile import NamedTemporaryFile
from xml.etree import ElementTree
from zipfile import ZipFile, ZipInfo, ZIP_STORED

ROOT = Path(__file__).resolve().parent
ARTIFACT_EXTENSIONS = {".jar", ".pom", ".module", ".zip", ".aar", ".json"}


def mvn_files(cache):
    entries = {}
    for artifact in sorted(cache.glob("*/*/*/*/*")):
        if not artifact.is_file() or artifact.suffix not in ARTIFACT_EXTENSIONS:
            continue
        group, module, version, recorded_hash, name = artifact.relative_to(cache).parts
        relative = PurePosixPath("maven", *group.split("."), module, version, name).as_posix()
        data = artifact.read_bytes()
        if int(sha1(data, usedforsecurity=False).hexdigest(), 16) != int(recorded_hash, 16):
            raise ValueError(f"Gradle cache hash mismatch: {artifact}")
        if relative in entries and data != entries[relative]:
            raise ValueError(f"Conflicting artifacts at {relative}")
        entries[relative] = data
    if not entries:
        raise ValueError(f"No resolved Gradle files under {cache}")
    return entries


def license_inventory(entries):
    result = {}
    for name, data in entries.items():
        if not name.endswith(".pom"):
            continue
        root = ElementTree.fromstring(data)
        notices = [
            {"name": item.findtext("./{*}name"), "url": item.findtext("./{*}url")}
            for item in root.findall("./{*}licenses/{*}license")
        ]
        if notices:
            result[name] = notices
    return result


def write_bundle(output, entries):
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, delete=False) as stream:
        staged = Path(stream.name)
        try:
            with stream, ZipFile(stream, "w", compression=ZIP_STORED) as out:
                for name, data in sorted(entries.items()):
                    out.writestr(ZipInfo(name), data)
            staged.replace(output)
        finally:
            staged.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gradle-home", type=Path, required=True)
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--notice", type=Path, action="append", default=[])
    args = parser.parse_args()
    entries = mvn_files(args.gradle_home / "caches/modules-2/files-2.1")
    licenses = license_inventory(entries)
    for notice in args.notice:
        entries[f"licenses/{notice.name}"] = notice.read_bytes()
    entries["licenses/Apache-2.0.txt"] = (ROOT / "LICENSE").read_bytes()
    entries["licenses/component-licenses.json"] = (json.dumps(licenses, indent=2) + "\n").encode()
    manifest = {name: sha256(data).hexdigest() for name, data in sorted(entries.items())}
    entries["SHA256SUMS.json"] = (json.dumps(manifest, indent=2) + "\n").encode()
    write_bundle(args.output, entries)
    print(f"{args.output.name}: {sum(name.startswith('maven/') for name in entries)} Maven files")


if __name__ == "__main__":
    main()

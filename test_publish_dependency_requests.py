import hashlib
import json
from pathlib import Path
from subprocess import CompletedProcess
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import publish_dependency_requests as publisher


class PublishDependencyRequestsTests(unittest.TestCase):
    def setUp(self):
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.work = Path(temp.name)
        self.content = b"<project><modelVersion>4.0.0</modelVersion></project>"
        self.digest = hashlib.sha256(self.content).hexdigest()
        self.item = {"coordinate": "example:loader:1.0@pom",
                     "url": "https://repo.maven.apache.org/maven2/example/loader/1.0/loader-1.0.pom"}

    def download(self, url, file, pin):
        file.parent.mkdir(parents=True, exist_ok=True)
        file.write_bytes(self.content)
        return {"sha256": self.digest, "evidence": "matched-upstream-download", "upstream_url": url}

    def test_checks_source_against_coordinate_and_keeps_game_files_local(self):
        for url in (self.item["url"].replace("1.0.pom", "2.0.pom"),
                    self.item["url"].replace("repo.maven.apache.org", "example.org"),
                    self.item["url"] + "?source=other"):
            with self.subTest(url=url), self.assertRaises(ValueError):
                publisher.source({**self.item, "url": url})
        with self.assertRaisesRegex(ValueError, "runner-local"):
            publisher.source({"coordinate": "com.mojang:logging:1.1.1", "url":
                              "https://libraries.minecraft.net/com/mojang/logging/1.1.1/logging-1.1.1.jar"})

    def test_neoforge_mojang_meta_accepts_only_minecraft_dependency_metadata(self):
        base = "https://maven.neoforged.net/mojang-meta/"
        path = "net/neoforged/minecraft-dependencies/26.1.2/minecraft-dependencies-26.1.2"
        for extension in ("module", "pom"):
            item = {"coordinate": f"net.neoforged:minecraft-dependencies:26.1.2@{extension}",
                    "url": f"{base}{path}.{extension}"}
            self.assertEqual(publisher.source(item), (f"maven/{path}.{extension}", None))
        with self.assertRaisesRegex(ValueError, "configured upstream"):
            publisher.source({"coordinate": "net.neoforged:minecraft-dependencies:26.1.2",
                              "url": f"{base}{path}.jar"})
        with self.assertRaisesRegex(ValueError, "configured upstream"):
            publisher.source({"coordinate": "net.neoforged:other:26.1.2@pom",
                              "url": f"{base}net/neoforged/other/26.1.2/other-26.1.2.pom"})

    def test_blamejared_ingress_requires_the_exact_jei_coordinate(self):
        path = "mezz/jei/jei-1.20.1-fabric/15.20.0.129/jei-1.20.1-fabric-15.20.0.129.jar"
        item = {"coordinate": "mezz.jei:jei-1.20.1-fabric:15.20.0.129",
                "url": publisher.JEI_MAVEN + path, "sha256": self.digest}
        self.assertEqual(publisher.source(item), ("maven/" + path, self.digest))
        with self.assertRaisesRegex(ValueError, "configured upstream"):
            publisher.source({**item, "url": item["url"].replace(".129", ".130")})
        with self.assertRaisesRegex(ValueError, "configured upstream"):
            publisher.source({**self.item, "url": publisher.JEI_MAVEN + "example/loader/1.0/loader-1.0.pom"})

    def test_jei_bundle_includes_the_upstream_mit_notice(self):
        path = "maven/mezz/jei/example/1.0/example-1.0.jar"
        file = self.work / "example.jar"
        file.write_bytes(b"example")
        with patch.object(publisher, "receive", side_effect=self.download) as download:
            _, assets, provenance = publisher.package({"id": "jei"},
                                                       {path: (file, {"sha256": hashlib.sha256(b"example").hexdigest()})},
                                                       self.work)
        license_path = "licenses/JEI-LICENSE.txt"
        download.assert_called_once_with(publisher.JEI_LICENSE, self.work / license_path, publisher.JEI_LICENSE_SHA256)
        name, archive_path = next(iter(assets.items()))
        with ZipFile(archive_path) as archive:
            self.assertEqual(archive.read(license_path), self.content)
        self.assertEqual(provenance[name]["components"][license_path]["sha256"], self.digest)

    def test_requires_an_upstream_checksum_or_a_pinned_sha256(self):
        with patch.object(publisher, "receive", side_effect=self.download):
            with self.assertRaisesRegex(ValueError, "no checksum sidecar"):
                publisher.prepare(self.item, self.work)
            name, path, proof = publisher.prepare({**self.item, "sha256": self.digest}, self.work)
        self.assertEqual(name, "maven/example/loader/1.0/loader-1.0.pom")
        self.assertEqual(path.read_bytes(), self.content)
        self.assertEqual(proof["requested_sha256"], self.digest)

    def test_maven_release_is_repeatable_and_contains_exact_bytes(self):
        with patch.object(publisher, "receive", side_effect=self.download):
            name, file, proof = publisher.prepare({**self.item, "sha256": self.digest}, self.work)
        request = {"id": "example-request"}
        tag, assets, provenance = publisher.package(request, {name: (file, proof)}, self.work)
        repeat, _, second_proof = publisher.package(request, {name: (file, proof)}, self.work)
        self.assertEqual(repeat, tag)
        self.assertEqual(second_proof, provenance)
        with ZipFile(assets[f"{tag}-maven.zip"]) as archive:
            self.assertEqual(archive.read(name), self.content)
            self.assertEqual(json.loads(archive.read("SHA256SUMS.json")), {name: self.digest})

    def test_invalid_draft_asset_cannot_go_public(self):
        path = self.work / "artifact.pom"
        path.write_bytes(self.content)
        provenance = {path.name: {"evidence": "matched-upstream-download", "sha256": self.digest,
                                  "upstream_url": self.item["url"]}}
        state = json.dumps({"isDraft": True, "assets": []})
        with (patch.object(publisher.subprocess, "run", return_value=CompletedProcess([], 0, stdout=state)),
              patch.object(publisher, "github", return_value=state) as github,
              patch.object(publisher, "upload_missing"), patch.object(publisher, "verify_readback") as verify):
            with self.assertRaisesRegex(ValueError, "Draft asset readback failed"):
                publisher.release("requested-test", {path.name: path}, provenance, self.work, "a" * 40)
        self.assertFalse(any(call.args[:2] == ("release", "edit") for call in github.call_args_list))
        verify.assert_not_called()

    def test_registers_a_verified_bundle_for_the_requested_pipeline(self):
        pipeline, bundles, archives = {}, {}, {}
        tag = "requested-example"
        artifact = {"requested-example-maven.zip": {
            "sha256": self.digest, "evidence": "generated-maven-bundle",
        }}
        publisher.register(tag, artifact, pipeline, bundles, archives)
        publisher.register(tag, artifact, pipeline, bundles, archives)
        self.assertEqual(pipeline, {"maven_bundles": [tag]})
        self.assertEqual(bundles[tag], {"release": tag, "file": "requested-example-maven.zip", "sha256": self.digest})
        self.assertEqual(archives, {})


if __name__ == "__main__":
    unittest.main()

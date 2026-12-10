from hashlib import sha256
from io import BytesIO
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from zipfile import ZipFile

import check_dependency_requests as queue
import modporter_dependencies as dependencies


class DependencyRequestTests(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.tag = "test-dependencies"
        self.archive = "test-dependencies-maven.zip"
        self.coordinate = "example:loader:1.0:config@json"
        self.member = queue.maven_member(self.coordinate)
        self.data = b'{"version":"1.0"}'

    def published(self, include_member=True):
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            if include_member:
                archive.writestr(self.member, self.data)
        payload = stream.getvalue()
        record = {"evidence": "matched-upstream-download",
                  "upstream_url": "https://example.org/config.json", "sha256": sha256(self.data).hexdigest()}
        provenance = json.dumps({"release": self.tag, "assets": {
            self.archive: {"sha256": sha256(payload).hexdigest(), "components": {self.member: record}},
        }}).encode()
        assets = {self.tag: {self.archive: sha256(payload).hexdigest(),
                             "PROVENANCE.json": sha256(provenance).hexdigest(), "SHA256SUMS": "0" * 64}}
        return assets, provenance, payload

    def test_apply_clears_complete_requests_but_fails_and_keeps_partial_requests(self):
        assets, provenance, payload = self.published()
        present = {"coordinate": self.coordinate}
        ready = {"id": "ready", "files": [present]}
        partial = {"id": "partial", "files": [present, {"coordinate": "example:loader:1.0:sources"}]}
        path, report, output = (self.root / name for name in ("queue.json", "report.json", "output"))
        path.write_text(json.dumps({"requests": [ready, partial]}), encoding="utf-8")
        argv = ["check", "--queue", str(path), "--report", str(report), "--apply"]
        with (patch("sys.argv", argv), patch.dict("os.environ", {"GITHUB_OUTPUT": str(output)}),
              patch.object(queue, "release_assets", return_value=assets),
              patch.object(queue, "small_response", return_value=provenance),
              patch.object(queue, "open_upstream", return_value=BytesIO(payload)) as download):
            self.assertEqual(queue.main(), 1)
        self.assertEqual(download.call_count, 1)
        self.assertEqual(json.loads(path.read_text(encoding="utf-8"))["requests"], [partial])
        self.assertEqual(output.read_text(encoding="utf-8"), "changed=true\n")
        rows = json.loads(report.read_text(encoding="utf-8"))["requests"]
        self.assertTrue(rows[0]["ready"])
        self.assertEqual(rows[1]["files"][1]["state"], "pending")

    def test_provenance_claim_without_exact_zip_member_stays_pending(self):
        assets, provenance, payload = self.published(include_member=False)
        request = {"id": "missing-member", "files": [{"coordinate": self.coordinate}]}
        with (patch.object(queue, "small_response", return_value=provenance),
              patch.object(queue, "open_upstream", return_value=BytesIO(payload))):
            pending, report = queue.audit([request], assets, self.root)
        self.assertEqual(pending, [request])
        self.assertIn("Expected exactly one ZIP entry", report[0]["files"][0]["release_errors"][self.tag])

    def test_pipeline_requires_the_pinned_archive(self):
        assets, _, _ = self.published()
        target = {"coordinate": self.coordinate}
        self.assertEqual(len(list(queue.candidates(target, None, assets))), 1)
        pin = {"release": self.tag, "file": self.archive, "sha256": "0" * 64}
        with patch.dict(queue.MAVEN_BUNDLES, {"test": pin}):
            self.assertEqual(list(queue.candidates(target, {"maven_bundles": ["test"]}, assets)), [])

    def test_runner_input_must_match_the_pipeline_pin(self):
        coordinate = "com.mojang:logging:1.1.1@pom"
        relative = queue.maven_member(coordinate).removeprefix("maven/")
        digest = sha256(self.data).hexdigest()
        repository = {"url": dependencies.MOJANG_MAVEN, "modules": ["com.mojang:logging"],
                      "files": {relative: digest}}
        manifest = self.root / "pipeline.json"
        manifest.write_text(json.dumps({"runner_maven": [repository]}), encoding="utf-8")
        matched = {"coordinate": coordinate, "url": dependencies.MOJANG_MAVEN + relative, "sha256": digest}
        requests = [{"id": "ready", "pipeline": "test", "files": [matched]},
                    {"id": "mismatch", "pipeline": "test", "files": [{**matched, "sha256": "0" * 64}]}]
        with (patch.dict(queue.PIPELINES, {"test": manifest}),
              patch.object(queue, "stage_runner_maven") as stage):
            pending, rows = queue.audit(requests, {}, self.root)
        self.assertEqual(pending, requests[1:])
        self.assertEqual(rows[0]["files"][0]["source"], "runner-maven")
        stage.assert_called_once()

    def test_shared_fetch_does_not_stage_runner_maven_files(self):
        manifest = self.root / "pipeline.json"
        manifest.write_text(json.dumps({"archives": ["gradle-8.14.4-bin.zip"], "runner_maven": [{}]}), encoding="utf-8")
        argv = ["dependencies", "fetch", "--pipeline", "test", "--directory", str(self.root)]
        with (patch.dict(dependencies.PIPELINES, {"test": manifest}), patch("sys.argv", argv),
              patch.object(dependencies, "fetch") as fetch, patch.object(dependencies, "stage_runner_maven") as stage):
            dependencies.main()
        fetch.assert_called_once()
        stage.assert_not_called()

    def test_maven_fallback_is_skipped_when_its_bundle_is_pinned(self):
        manifest = self.root / "pipeline.json"
        fallback = {"fallback_for_bundle": "published-metadata"}
        manifest.write_text(json.dumps({"maven": [fallback]}), encoding="utf-8")
        argv = ["dependencies", "init", "--pipeline", "test", "--output", str(self.root / "init.gradle")]
        with (patch.dict(dependencies.PIPELINES, {"test": manifest}), patch("sys.argv", argv),
              patch.object(dependencies, "stage_route_maven", return_value=[]) as direct,
              patch.object(dependencies, "stage_maven_repository", return_value=[]),
              patch.object(dependencies, "write_init")):
            dependencies.main()
            self.assertEqual(direct.call_args.args[1], [fallback])
            direct.reset_mock()
            manifest.write_text(json.dumps({"maven": [fallback], "maven_bundles": ["published-metadata"]}),
                                encoding="utf-8")
            dependencies.main()
            direct.assert_not_called()


if __name__ == "__main__":
    unittest.main()

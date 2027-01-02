from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import subprocess
import sys
import tempfile
import threading
import unittest
import zipfile
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[1]
VERIFY_PATH = ROOT / ".github/scripts/verify_web_artifact_inventory.py"
FLUTTER_INVENTORY_PATH = ROOT.parent / "flutter-app/tool/ci/web_bundle_inventory.py"


def load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"cannot load {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


verifier = load_module(VERIFY_PATH, "web_publish_verifier_test_target")
producer_inventory = load_module(FLUTTER_INVENTORY_PATH, "web_publish_producer_inventory")


def zip_files(files: dict[str, bytes]) -> bytes:
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w", zipfile.ZIP_DEFLATED) as archive:
        for name, content in files.items():
            archive.writestr(name, content)
    return stream.getvalue()


class FakeGithub:
    def __init__(self, bundles: dict[str, bytes], inventories: dict[str, bytes], pair: dict[str, object]):
        pair_bytes = (json.dumps(pair, indent=2, sort_keys=True) + "\n").encode()
        self.artifacts = {
            "303": zip_files({"web-build-pair-reference.json": pair_bytes}),
            "101": bundles["zip"],
            "102": inventories["zip"],
            "202": zip_files({"web-build-pair-reference.json": pair_bytes}),
            "203": bundles["zip"],
            "204": inventories["zip"],
        }
        self.signed_download_authorizations: list[str | None] = []
        self.requested_paths: list[str] = []
        self.attempt_run = {
            "id": 42, "workflow_id": 77, "head_sha": "a" * 40,
            "head_branch": "stage", "event": "push", "status": "in_progress",
            "conclusion": None, "run_attempt": 2,
        }
        self.artifact_rows = [
            {"id": 202, "name": "web-build-pair-reference-attempt1", "expired": False},
            {"id": 203, "name": "web-build-attempt1", "expired": False},
            {"id": 204, "name": "web-build-inventory-attempt1", "expired": False},
            {"id": 303, "name": "web-build-pair-reference-attempt2", "expired": False},
            {"id": 101, "name": "web-build-attempt2", "expired": False},
            {"id": 102, "name": "web-build-inventory-attempt2", "expired": False},
        ]
        self.comparator = FLUTTER_INVENTORY_PATH.read_bytes()
        owner = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:  # noqa: N802
                path = urlsplit(self.path).path
                owner.requested_paths.append(path)
                if path.startswith("/signed/"):
                    owner.signed_download_authorizations.append(self.headers.get("Authorization"))
                    artifact_id = path.rsplit("/", 1)[-1]
                    body = owner.artifacts[artifact_id]
                    self.send_response(200)
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
                    return
                if self.headers.get("Authorization") != "Bearer test-token":
                    self.send_error(401)
                    return
                if path.endswith("/actions/workflows/web-artifact-publish.yml"):
                    self._json({"id": 77, "state": "active"})
                elif path.endswith("/actions/runs/42/attempts/2"):
                    self._json(owner.attempt_run)
                elif "/actions/runs/42/attempts/2/jobs" in path:
                    self._json({"jobs": [{"name": "Validate and Build Web", "run_attempt": 2, "conclusion": "success"}]})
                elif path.endswith("/actions/runs/42/artifacts"):
                    self._json({"artifacts": owner.artifact_rows})
                elif "/actions/artifacts/" in path and path.endswith("/zip"):
                    artifact_id = path.split("/actions/artifacts/", 1)[1].split("/", 1)[0]
                    self.send_response(302)
                    self.send_header("Location", f"http://127.0.0.1:{self.server.server_port}/signed/{artifact_id}")
                    self.end_headers()
                elif "/contents/tool/ci/web_bundle_inventory.py" in path:
                    self._json({"type": "file", "encoding": "base64", "content": base64.b64encode(owner.comparator).decode()})
                else:
                    self.send_error(404)

            def _json(self, value: object) -> None:
                body = json.dumps(value).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, format: str, *args: object) -> None:
                return

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()
        self.api_base = f"http://127.0.0.1:{self.server.server_port}"

    def close(self) -> None:
        self.server.shutdown()
        self.thread.join(timeout=5)
        self.server.server_close()


class WebArtifactInventoryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.repo = self.root / "web-repo"
        self.repo.mkdir()
        self.git("init", "-q")
        self.git("config", "user.name", "Fixture")
        self.git("config", "user.email", "fixture@example.invalid")
        self.write(".github/workflows/navigation-validation.yml", b"trusted workflow\n")
        self.write("package.json", b"{\"scripts\":{}}\n")
        self.git("add", ".")
        self.git("commit", "-qm", "trusted base")
        self.base_sha = self.git("rev-parse", "HEAD")

        self.source_sha = "a" * 40
        self.run_id = "42"
        self.run_attempt = 2
        self.lane = "stage"
        self.producer_bundle = self.root / "producer-bundle"
        self.producer_bundle.mkdir()
        bundle_metadata = {
            "flutter_git_sha": self.source_sha[:7],
            "producer_source_sha": self.source_sha,
            "producer_run_id": self.run_id,
            "producer_run_attempt": self.run_attempt,
            "source_branch": self.lane,
            "build_time_utc": "2027-01-01T00:00:00Z",
        }
        self.bundle_files = {
            "index.html": b"<html>trusted</html>\n",
            "build_metadata.json": (json.dumps(bundle_metadata, indent=2) + "\n").encode(),
            ".well-known/public.json": b"{\"ok\":true}\n",
        }
        for name, content in self.bundle_files.items():
            path = self.producer_bundle / name
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(content)
            self.write(name, content)
        self.git("add", ".")
        self.git("commit", "-qm", "publish candidate")
        self.candidate_sha = self.git("rev-parse", "HEAD")

        inventory_meta = {
            "profile": "publish", "lane": self.lane, "flutter_git_sha": self.source_sha,
            "source_ref": self.lane, "defines_sha256": "b" * 64,
            "effective_defines_sha256": "c" * 64, "toolchain": {"flutterVersion": "test"},
            "runtime_build_sha": self.source_sha[:7], "run_id": self.run_id,
            "run_attempt": self.run_attempt, "build_time_utc": bundle_metadata["build_time_utc"],
        }
        inventory = producer_inventory.create_inventory(self.producer_bundle, inventory_meta)
        inventory_bytes = (json.dumps(inventory, indent=2, sort_keys=True) + "\n").encode()
        inventory_sha = hashlib.sha256(inventory_bytes).hexdigest()
        self.pair = producer_inventory.create_publish_pair_reference(
            lane=self.lane, source_sha=self.source_sha, run_id=self.run_id,
            run_attempt=self.run_attempt, bundle_artifact_id="101", inventory_artifact_id="102",
            inventory_sha256=inventory_sha,
        )
        self.github = FakeGithub(
            {"zip": zip_files(self.bundle_files)},
            {"zip": zip_files({"web-build.inventory.json": inventory_bytes})},
            self.pair,
        )

    def tearDown(self) -> None:
        self.github.close()
        self.temp.cleanup()

    def write(self, relative: str, content: bytes) -> None:
        path = self.repo / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(content)

    def git(self, *args: str) -> str:
        result = subprocess.run(["git", *args], cwd=self.repo, check=True, text=True, capture_output=True)
        return result.stdout.strip()

    def verify(self, candidate: str | None = None, base: str | None = None) -> dict[str, object]:
        return verifier.verify_publish_tree(
            repo_root=self.repo, candidate_sha=candidate or self.candidate_sha,
            base_sha=base if base is not None else self.base_sha, lane=self.lane,
            producer_repository="belluga/belluga_now_front", api_base=self.github.api_base,
            token="test-token",
        )

    def test_authenticates_attempt_and_verifies_producer_and_candidate_trees(self) -> None:
        proof = self.verify()
        self.assertEqual(verifier.PROOF_SCHEMA, proof["schema"])
        self.assertEqual(self.candidate_sha, proof["web_sha"])
        self.assertEqual(self.source_sha, proof["producer_source_sha"])
        self.assertEqual("102", proof["inventory_artifact_id"])
        self.assertTrue(self.github.signed_download_authorizations)
        self.assertTrue(all(value is None for value in self.github.signed_download_authorizations))
        self.assertIn("/repos/belluga/belluga_now_front/actions/runs/42/attempts/2", self.github.requested_paths)
        self.assertNotIn("/repos/belluga/belluga_now_front/actions/runs/42", self.github.requested_paths)

    def test_replay_inputs_must_match_the_published_attempt(self) -> None:
        with self.assertRaisesRegex(verifier.VerificationError, "run ID does not match"):
            verifier.verify_publish_tree(
                repo_root=self.repo, candidate_sha=self.candidate_sha, base_sha=self.base_sha,
                lane=self.lane, producer_repository="belluga/belluga_now_front",
                api_base=self.github.api_base, token="test-token",
                expected_producer_run_id="43", expected_producer_run_attempt=2,
            )

    def test_exact_replay_accepts_successful_build_when_later_publish_step_failed(self) -> None:
        self.github.attempt_run.update(status="completed", conclusion="failure")
        proof = verifier.verify_publish_tree(
            repo_root=self.repo, candidate_sha=self.candidate_sha, base_sha=self.base_sha,
            lane=self.lane, producer_repository="belluga/belluga_now_front",
            api_base=self.github.api_base, token="test-token",
            expected_producer_run_id=self.run_id, expected_producer_run_attempt=self.run_attempt,
        )
        self.assertEqual(self.run_id, proof["producer_run_id"])
        self.assertEqual(self.run_attempt, proof["producer_run_attempt"])

    def test_rejects_foreign_event_wrong_sha_branch_and_attempt_metadata(self) -> None:
        for key, value, message in (
            ("event", "pull_request", "event is not authorized"),
            ("head_sha", "f" * 40, "SHA does not match"),
            ("head_branch", "main", "ref does not match"),
            ("run_attempt", 1, "attempt does not match"),
        ):
            with self.subTest(key=key):
                original = self.github.attempt_run[key]
                self.github.attempt_run[key] = value
                try:
                    with self.assertRaisesRegex(verifier.VerificationError, message):
                        self.verify()
                finally:
                    self.github.attempt_run[key] = original

    def test_rejects_unavailable_original_attempt_artifact(self) -> None:
        self.github.artifact_rows = [row for row in self.github.artifact_rows if row["id"] != 102]
        with self.assertRaisesRegex(verifier.VerificationError, "web-build-inventory-attempt2 is unavailable"):
            self.verify()

    def test_rejects_extra_candidate_file_even_when_metadata_is_unchanged(self) -> None:
        self.write("unexpected.js", b"extra\n")
        self.git("add", "unexpected.js")
        self.git("commit", "-qm", "extra file")
        with self.assertRaisesRegex(verifier.VerificationError, "unexpected.js"):
            self.verify(candidate=self.git("rev-parse", "HEAD"))

    def test_rejects_extra_missing_and_altered_candidate_files_before_merge(self) -> None:
        baseline = self.candidate_sha
        self.write("extra.js", b"extra\n")
        self.git("add", "extra.js")
        self.git("commit", "-qm", "extra public file")
        with self.assertRaisesRegex(verifier.VerificationError, "extra file: extra.js"):
            self.verify(candidate=self.git("rev-parse", "HEAD"))

        self.git("reset", "--hard", baseline)
        (self.repo / "index.html").unlink()
        self.git("add", "-u")
        self.git("commit", "-qm", "missing public file")
        with self.assertRaisesRegex(verifier.VerificationError, "missing file: index.html"):
            self.verify(candidate=self.git("rev-parse", "HEAD"))

        self.git("reset", "--hard", baseline)
        self.write("index.html", b"<html>altered</html>\n")
        self.git("add", "index.html")
        self.git("commit", "-qm", "altered public file")
        with self.assertRaisesRegex(verifier.VerificationError, "changed file: index.html"):
            self.verify(candidate=self.git("rev-parse", "HEAD"))

    def test_rejects_missing_candidate_file(self) -> None:
        (self.repo / "index.html").unlink()
        self.git("add", "-u")
        self.git("commit", "-qm", "remove public file")
        with self.assertRaisesRegex(verifier.VerificationError, "missing file: index.html"):
            self.verify(candidate=self.git("rev-parse", "HEAD"))

    def test_rejects_altered_candidate_file(self) -> None:
        self.write("index.html", b"<html>changed</html>\n")
        self.git("add", "index.html")
        self.git("commit", "-qm", "alter public file")
        with self.assertRaisesRegex(verifier.VerificationError, "changed file: index.html"):
            self.verify(candidate=self.git("rev-parse", "HEAD"))

    def test_rejects_generated_pr_control_plane_drift_under_protected_base_workflow(self) -> None:
        self.write("package.json", b"{\"scripts\":{\"postinstall\":\"untrusted\"}}\n")
        self.git("add", "package.json")
        self.git("commit", "-qm", "control plane change")
        with self.assertRaisesRegex(verifier.VerificationError, "protected workflow, test, or repository control"):
            self.verify(candidate=self.git("rev-parse", "HEAD"))

    def test_rejects_wrong_trusted_base(self) -> None:
        with self.assertRaisesRegex(verifier.VerificationError, "protected workflow"):
            self.verify(base="0" * 40)

    def test_prevents_stale_head_or_divergent_merged_tree_from_promotion(self) -> None:
        workflow = (ROOT / ".github/workflows/web-artifact-inventory.yml").read_text(encoding="utf-8")
        self.assertIn('gh pr checks "$PR_NUMBER"', workflow)
        self.assertIn('gh pr merge "$PR_NUMBER" --repo "$GITHUB_REPOSITORY" --merge --match-head-commit "$EXPECTED_HEAD_SHA"', workflow)
        self.assertIn('actual_head" != "$EXPECTED_HEAD_SHA"', workflow)

    def test_removes_direct_manual_dispatch_and_publishes_only_the_attested_merge_sha(self) -> None:
        self.assertFalse((ROOT / ".github/workflows/dispatch-docker-sync.yml").exists())
        workflow = (ROOT / ".github/workflows/web-artifact-inventory.yml").read_text(encoding="utf-8")
        self.assertIn('Notify Docker after proof publication', workflow)
        self.assertIn('"web_sha": "${{ steps.callback.outputs.web_sha }}"', workflow)
        self.assertIn('"web_proof_artifact_id": "${{ steps.callback.outputs.web_proof_artifact_id }}"', workflow)
        self.assertIn("github.event_name == 'push'", workflow)
        self.assertIn("github.event_name == 'workflow_dispatch'", workflow)
        flutter_workflow = (ROOT.parent / "flutter-app/.github/workflows/web-artifact-publish.yml").read_text(encoding="utf-8")
        self.assertIn("inputs[flutter_run_id]", flutter_workflow)
        self.assertIn("inputs[flutter_run_attempt]", flutter_workflow)


if __name__ == "__main__":
    unittest.main(verbosity=2)

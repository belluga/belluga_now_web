from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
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
        self.job_rows = [{"name": "Validate and Build Web", "run_attempt": 2, "conclusion": "success"}]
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
                    self._json({"jobs": owner.job_rows})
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

    def verify(
        self, candidate: str | None = None, base: str | None = None,
        expected_run_id: str | None = None, expected_run_attempt: int | None = None,
    ) -> dict[str, object]:
        return verifier.verify_publish_tree(
            repo_root=self.repo, candidate_sha=candidate or self.candidate_sha,
            base_sha=base if base is not None else self.base_sha, lane=self.lane,
            producer_repository="belluga/belluga_now_front", api_base=self.github.api_base,
            token="test-token", expected_producer_run_id=expected_run_id,
            expected_producer_run_attempt=expected_run_attempt,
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

    def test_generated_pr_protected_push_and_exact_replay_use_successful_build_as_authority(self) -> None:
        self.github.attempt_run.update(status="completed", conclusion="failure")
        for route in ("generated-pr", "protected-push", "exact-replay"):
            with self.subTest(route=route):
                expected_run_id = self.run_id if route == "exact-replay" else None
                expected_run_attempt = self.run_attempt if route == "exact-replay" else None
                proof = self.verify(expected_run_id=expected_run_id, expected_run_attempt=expected_run_attempt)
                self.assertEqual(self.run_id, proof["producer_run_id"])
                self.assertEqual(self.run_attempt, proof["producer_run_attempt"])

    def test_failed_or_unavailable_exact_build_job_blocks_pr_push_and_replay(self) -> None:
        self.github.attempt_run.update(status="completed", conclusion="failure")
        build_job_outcomes = (
            ("failed", [{"name": "Validate and Build Web", "run_attempt": 2, "conclusion": "failure"}]),
            ("unavailable", []),
            ("wrong-attempt", [{"name": "Validate and Build Web", "run_attempt": 1, "conclusion": "success"}]),
        )
        for route in ("generated-pr", "protected-push", "exact-replay"):
            for outcome, rows in build_job_outcomes:
                with self.subTest(route=route, outcome=outcome):
                    self.github.job_rows = rows
                    expected_run_id = self.run_id if route == "exact-replay" else None
                    expected_run_attempt = self.run_attempt if route == "exact-replay" else None
                    with self.assertRaisesRegex(verifier.VerificationError, "exact producer attempt lacks a successful"):
                        self.verify(expected_run_id=expected_run_id, expected_run_attempt=expected_run_attempt)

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

    def _merge_step_script(self) -> str:
        workflow = (ROOT / ".github/workflows/web-artifact-inventory.yml").read_text(encoding="utf-8")
        lines = workflow.splitlines()
        marker = "      - name: Merge verified head only"
        start = lines.index(marker)
        run_line = next(index for index in range(start + 1, len(lines)) if lines[index].lstrip().startswith("run: |"))
        run_indent = len(lines[run_line]) - len(lines[run_line].lstrip())
        body_indent = run_indent + 2
        body: list[str] = []
        for line in lines[run_line + 1:]:
            if line and (len(line) - len(line.lstrip())) < body_indent:
                break
            body.append(line[body_indent:] if line else "")
        return textwrap.dedent("\n".join(body))

    def _run_merge_step(self, scenario: str) -> tuple[subprocess.CompletedProcess[str], list[list[str]]]:
        commands_dir = self.root / "fake-bin"
        commands_dir.mkdir(exist_ok=True)
        call_log = self.root / f"gh-{scenario}.jsonl"
        gh_stub = commands_dir / f"gh-{scenario}"
        gh_stub.write_text(
            "#!/usr/bin/env python3\n"
            "import json, os, pathlib, sys\n"
            "args = sys.argv[1:]\n"
            "log = pathlib.Path(os.environ['GH_CALL_LOG'])\n"
            "with log.open('a', encoding='utf-8') as handle:\n"
            "    handle.write(json.dumps(args) + '\\n')\n"
            "if args[:2] == ['pr', 'view']:\n"
            "    mode = os.environ['GH_SCENARIO']\n"
            "    count_path = pathlib.Path(os.environ['GH_VIEW_COUNT'])\n"
            "    count = int(count_path.read_text() if count_path.exists() else '0') + 1\n"
            "    count_path.write_text(str(count))\n"
            "    if mode == 'api-error':\n"
            "        raise SystemExit(17)\n"
            "    if mode == 'malformed-json':\n"
            "        print('{not-json')\n"
            "    elif mode == 'head-move' or (mode == 'late-head-move' and count == 4):\n"
            "        print(json.dumps({'headRefOid': 'f' * 40, 'statusCheckRollup': []}))\n"
            "    elif mode == 'failed-check':\n"
            "        print(json.dumps({'headRefOid': os.environ['EXPECTED_HEAD_SHA'], 'statusCheckRollup': [\n"
            "            {'__typename': 'CheckRun', 'name': 'Lane Promotion Policy', 'status': 'COMPLETED', 'conclusion': 'FAILURE'}]}))\n"
            "    elif count == 1:\n"
            "        print(json.dumps({'headRefOid': os.environ['EXPECTED_HEAD_SHA'], 'statusCheckRollup': None}))\n"
            "    elif count == 2:\n"
            "        print(json.dumps({'headRefOid': os.environ['EXPECTED_HEAD_SHA'], 'statusCheckRollup': [\n"
            "            {'__typename': 'CheckRun', 'name': 'Lane Promotion Policy', 'status': 'IN_PROGRESS', 'conclusion': None},\n"
            "            {'__typename': 'CheckRun', 'name': 'navigation', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]}))\n"
            "    else:\n"
            "        print(json.dumps({'headRefOid': os.environ['EXPECTED_HEAD_SHA'], 'statusCheckRollup': [\n"
            "            {'__typename': 'CheckRun', 'name': 'Lane Promotion Policy', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'},\n"
            "            {'__typename': 'CheckRun', 'name': 'navigation', 'status': 'COMPLETED', 'conclusion': 'SUCCESS'}]}))\n"
            "    raise SystemExit(0)\n"
            "if args[:2] == ['pr', 'merge']:\n"
            "    raise SystemExit(0)\n"
            "raise SystemExit('unexpected gh command: ' + repr(args))\n",
            encoding="utf-8",
        )
        gh_stub.chmod(0o755)
        gh_link = commands_dir / "gh"
        if gh_link.exists() or gh_link.is_symlink():
            gh_link.unlink()
        gh_link.symlink_to(gh_stub.name)
        sleep_stub = commands_dir / "sleep"
        sleep_stub.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
        sleep_stub.chmod(0o755)
        result = subprocess.run(
            ["bash", "-euo", "pipefail", "-c", self._merge_step_script()],
            cwd=ROOT, text=True, capture_output=True, check=False,
            env={
                **os.environ,
                "PATH": f"{commands_dir}:{os.environ['PATH']}",
                "GH_CALL_LOG": str(call_log),
                "GH_VIEW_COUNT": str(self.root / f"gh-{scenario}-views"),
                "GH_SCENARIO": scenario,
                "GH_TOKEN": "test-token",
                "GITHUB_REPOSITORY": "belluga/belluga_now_web",
                "PR_NUMBER": "123",
                "EXPECTED_HEAD_SHA": "a" * 40,
            },
        )
        calls = [json.loads(line) for line in call_log.read_text(encoding="utf-8").splitlines()]
        return result, calls

    def test_prevents_stale_head_or_divergent_merged_tree_from_promotion(self) -> None:
        result, calls = self._run_merge_step("empty-pending-success")
        self.assertEqual(0, result.returncode, result.stderr)
        merge_calls = [call for call in calls if call[:2] == ["pr", "merge"]]
        self.assertEqual(1, len(merge_calls))
        self.assertIn("--match-head-commit", merge_calls[0])
        self.assertEqual("a" * 40, merge_calls[0][-1])
        view_calls = [call for call in calls if call[:2] == ["pr", "view"]]
        self.assertEqual(4, len(view_calls))
        self.assertTrue(all("headRefOid,statusCheckRollup" in call for call in view_calls))
        self.assertFalse(any(call[:2] == ["pr", "checks"] for call in calls))

        moved_head, moved_calls = self._run_merge_step("late-head-move")
        self.assertNotEqual(0, moved_head.returncode)
        self.assertFalse(any(call[:2] == ["pr", "merge"] for call in moved_calls))

        self.write("unexpected-after-merge.js", b"extra post-merge content\n")
        self.git("add", "unexpected-after-merge.js")
        self.git("commit", "-qm", "merged tree contains an unapproved file")
        merged_sha = self.git("rev-parse", "HEAD")
        with self.assertRaisesRegex(verifier.VerificationError, "extra file: unexpected-after-merge.js"):
            self.verify(candidate=merged_sha)

    def test_merge_poll_fails_closed_for_failed_checks_head_movement_and_api_errors(self) -> None:
        for scenario in ("failed-check", "head-move", "late-head-move", "api-error", "malformed-json"):
            with self.subTest(scenario=scenario):
                result, calls = self._run_merge_step(scenario)
                self.assertNotEqual(0, result.returncode)
                self.assertFalse(any(call[:2] == ["pr", "merge"] for call in calls))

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

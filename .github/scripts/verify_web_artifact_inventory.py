#!/usr/bin/env python3
"""Authenticate the Flutter publish attempt and compare a Web Git tree to its inventory."""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import importlib.util
import json
import os
import re
import shutil
import stat
import subprocess
import sys
import tempfile
import urllib.error
import urllib.parse
import urllib.request
import zipfile
from pathlib import Path, PurePosixPath
from typing import Any


PAIR_SCHEMA = "belluga-web-publish-pair-v1"
PROOF_SCHEMA = "belluga-web-post-merge-proof-v1"
PRODUCER_WORKFLOW = "web-artifact-publish.yml"
PUBLIC_CONTROL_PATHS = (
    ".github", ".gitignore", "package.json", "package-lock.json",
    "playwright.config.js", "tests",
)


class VerificationError(RuntimeError):
    pass


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):  # type: ignore[no-untyped-def]
        return None


def require(condition: bool, message: str) -> None:
    if not condition:
        raise VerificationError(message)


def api_request(url: str, token: str, *, accept: str = "application/vnd.github+json") -> bytes:
    request = urllib.request.Request(url, headers={
        "Accept": accept,
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "belluga-web-artifact-integrity",
    })
    opener = urllib.request.build_opener(NoRedirect)
    try:
        with opener.open(request, timeout=30) as response:
            return response.read()
    except urllib.error.HTTPError as error:
        raise VerificationError(f"GitHub API request failed with HTTP {error.code}: {urllib.parse.urlsplit(url).path}") from None
    except (OSError, urllib.error.URLError) as error:
        raise VerificationError(f"GitHub API request failed: {type(error).__name__}") from None


def api_json(url: str, token: str) -> dict[str, Any]:
    try:
        value = json.loads(api_request(url, token))
    except json.JSONDecodeError:
        raise VerificationError("GitHub API returned malformed JSON") from None
    if not isinstance(value, dict):
        raise VerificationError("GitHub API returned an unexpected JSON shape")
    return value


def artifact_zip(url: str, token: str) -> bytes:
    request = urllib.request.Request(url, headers={
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "X-GitHub-Api-Version": "2022-11-28",
        "User-Agent": "belluga-web-artifact-integrity",
    })
    try:
        with urllib.request.build_opener(NoRedirect).open(request, timeout=30) as response:
            if response.status == 200:
                return response.read()
            location = response.headers.get("Location")
            require(response.status == 302 and bool(location), "artifact download did not return a signed URL")
    except urllib.error.HTTPError as error:
        if error.code != 302 or not error.headers.get("Location"):
            raise VerificationError(f"artifact download failed with HTTP {error.code}") from None
        location = error.headers["Location"]
    except (OSError, urllib.error.URLError) as error:
        raise VerificationError(f"artifact download failed: {type(error).__name__}") from None
    try:
        with urllib.request.urlopen(urllib.request.Request(location), timeout=60) as response:
            return response.read()
    except (OSError, urllib.error.URLError) as error:
        raise VerificationError(f"signed artifact download failed: {type(error).__name__}") from None


def unpack_zip(data: bytes, destination: Path) -> list[Path]:
    files: list[Path] = []
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            members = archive.infolist()
            require(bool(members), "artifact archive is empty")
            seen: set[str] = set()
            for member in members:
                name = member.filename
                path = PurePosixPath(name)
                require(not path.is_absolute() and ".." not in path.parts and "\\" not in name,
                        "artifact archive contains an unsafe path")
                normalized = path.as_posix().rstrip("/")
                if not normalized:
                    continue
                require(normalized not in seen, "artifact archive contains duplicate paths")
                seen.add(normalized)
                mode = (member.external_attr >> 16) & 0xFFFF
                require(not stat.S_ISLNK(mode), "artifact archive contains a symbolic link")
                target = destination.joinpath(*path.parts)
                if member.is_dir():
                    target.mkdir(parents=True, exist_ok=True)
                    continue
                require(stat.S_IFMT(mode) in (0, stat.S_IFREG), "artifact archive contains a non-regular file")
                target.parent.mkdir(parents=True, exist_ok=True)
                with archive.open(member) as source, target.open("xb") as output:
                    shutil.copyfileobj(source, output)
                files.append(target)
    except (OSError, zipfile.BadZipFile, RuntimeError) as error:
        raise VerificationError(f"artifact archive is invalid: {type(error).__name__}") from None
    return files


def github_url(api_base: str, route: str) -> str:
    return api_base.rstrip("/") + "/" + route.lstrip("/")


def list_run_artifacts(api_base: str, repository: str, run_id: str, token: str) -> list[dict[str, Any]]:
    results: list[dict[str, Any]] = []
    for page in range(1, 101):
        query = urllib.parse.urlencode({"per_page": 100, "page": page})
        payload = api_json(github_url(api_base, f"repos/{repository}/actions/runs/{run_id}/artifacts?{query}"), token)
        artifacts = payload.get("artifacts")
        require(isinstance(artifacts, list), "workflow artifact response is malformed")
        results.extend(item for item in artifacts if isinstance(item, dict))
        if len(artifacts) < 100:
            return results
    raise VerificationError("workflow artifact pagination exceeded the bounded limit")


def producer_attempt(
    api_base: str, repository: str, run_id: str, run_attempt: int, source_sha: str,
    lane: str, token: str, *, replay: bool = False,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    workflow = api_json(github_url(api_base, f"repos/{repository}/actions/workflows/{PRODUCER_WORKFLOW}"), token)
    require(workflow.get("state") == "active", "canonical Flutter publish workflow is not active")
    run = api_json(github_url(
        api_base, f"repos/{repository}/actions/runs/{run_id}/attempts/{run_attempt}",
    ), token)
    require(str(run.get("id")) == run_id, "producer workflow run ID does not match the bundle metadata")
    require(run.get("workflow_id") == workflow.get("id"), "producer run belongs to a different workflow")
    require(run.get("head_sha") == source_sha, "producer run SHA does not match the full bundle source SHA")
    require(run.get("head_branch") == lane, "producer run ref does not match the Web lane")
    require(run.get("event") in {"push", "workflow_dispatch"}, "producer event is not authorized to publish")
    require(run.get("status") in {"in_progress", "completed"},
            "producer workflow run is not active or completed")
    if run.get("status") == "completed" and not replay:
        require(run.get("conclusion") == "success", "producer workflow attempt did not complete successfully")
    require(run.get("run_attempt") == run_attempt, "producer workflow attempt does not match the bundle metadata")

    jobs = api_json(github_url(
        api_base, f"repos/{repository}/actions/runs/{run_id}/attempts/{run_attempt}/jobs?per_page=100&page=1",
    ), token)
    job_rows = jobs.get("jobs")
    require(isinstance(job_rows, list), "producer job response is malformed")
    build_jobs = [
        job for job in job_rows if isinstance(job, dict)
        and job.get("name") == "Validate and Build Web"
        and job.get("run_attempt") == run_attempt
    ]
    require(len(build_jobs) == 1 and build_jobs[0].get("conclusion") == "success",
            "exact producer attempt lacks a successful Validate and Build Web job")
    return run, list_run_artifacts(api_base, repository, run_id, token)


def read_single_json_artifact(data: bytes, expected_name: str) -> dict[str, Any]:
    with tempfile.TemporaryDirectory(prefix="belluga-web-artifact-") as temporary:
        files = unpack_zip(data, Path(temporary))
        matches = [path for path in files if path.name == expected_name]
        require(len(matches) == 1 and len(files) == 1, f"artifact must contain only {expected_name}")
        try:
            value = json.loads(matches[0].read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            raise VerificationError(f"artifact {expected_name} is malformed") from None
        require(isinstance(value, dict), f"artifact {expected_name} has an unexpected shape")
        return value


def source_verifier(api_base: str, repository: str, source_sha: str, token: str, output: Path) -> None:
    route = f"repos/{repository}/contents/tool/ci/web_bundle_inventory.py?ref={urllib.parse.quote(source_sha, safe='')}"
    payload = api_json(github_url(api_base, route), token)
    require(payload.get("type") == "file" and payload.get("encoding") == "base64",
            "pinned Flutter source does not expose the canonical inventory comparator")
    encoded_content = payload.get("content")
    require(isinstance(encoded_content, str), "pinned Flutter inventory comparator is malformed")
    try:
        encoded = re.sub(r"\s+", "", encoded_content)
        code = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        raise VerificationError("pinned Flutter inventory comparator is malformed") from None
    require(len(code) > 0, "pinned Flutter inventory comparator is empty")
    output.write_bytes(code)


def run_comparator(verifier: Path, bundle: Path, inventory: Path, pair: dict[str, Any]) -> None:
    producer = pair["producer"]
    command = [
        sys.executable, str(verifier), "verify", str(bundle), str(inventory),
        "--run-id", producer["run_id"], "--run-attempt", str(producer["run_attempt"]),
        "--source-sha", producer["source_sha"], "--profile", "publish", "--lane", pair["lane"],
    ]
    environment = {key: value for key, value in os.environ.items()
                   if "TOKEN" not in key.upper() and "SECRET" not in key.upper()}
    result = subprocess.run(command, check=False, text=True, capture_output=True, env=environment)
    if result.returncode != 0:
        detail = (result.stderr + result.stdout).strip().replace("\x00", "")[:2000]
        raise VerificationError("canonical producer comparator rejected the bundle or candidate tree"
                                + (f": {detail}" if detail else ""))


def verify_control_surface(repo_root: Path, base_sha: str, candidate_sha: str) -> None:
    result = subprocess.run([
        "git", "-C", str(repo_root), "diff", "--quiet", base_sha, candidate_sha, "--",
        *PUBLIC_CONTROL_PATHS,
    ], check=False, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    require(result.returncode == 0, "generated Web PR changes protected workflow, test, or repository control files")


def verify_publish_tree(
    *, repo_root: Path, candidate_sha: str, base_sha: str | None, lane: str,
    producer_repository: str, api_base: str, token: str, inventory_output: Path | None = None,
    expected_producer_run_id: str | None = None,
    expected_producer_run_attempt: int | None = None,
) -> dict[str, Any]:
    require(lane in {"stage", "main"}, "Web proof lane must be stage or main")
    require(re.fullmatch(r"[0-9a-f]{40}", candidate_sha) is not None,
            "Web candidate SHA must be a full lowercase commit SHA")
    if base_sha:
        require(re.fullmatch(r"[0-9a-f]{40}", base_sha) is not None,
                "trusted Web base SHA must be a full lowercase commit SHA")
        verify_control_surface(repo_root, base_sha, candidate_sha)

    with tempfile.TemporaryDirectory(prefix="belluga-web-publish-verify-") as temporary:
        root = Path(temporary)
        candidate = root / "candidate"
        try:
            metadata = json.loads(subprocess.run(
                ["git", "-C", str(repo_root), "show", f"{candidate_sha}:build_metadata.json"],
                check=True, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            ).stdout)
        except (OSError, json.JSONDecodeError, subprocess.CalledProcessError):
            raise VerificationError("candidate build_metadata.json is missing or malformed") from None
        require(isinstance(metadata, dict), "candidate build_metadata.json has an unexpected shape")
        source_sha = metadata.get("producer_source_sha")
        run_id = metadata.get("producer_run_id")
        run_attempt = metadata.get("producer_run_attempt")
        require(isinstance(source_sha, str) and re.fullmatch(r"[0-9a-f]{40}", source_sha) is not None,
                "candidate metadata lacks a full producer source SHA")
        require(isinstance(run_id, str) and re.fullmatch(r"[0-9]+", run_id) is not None,
                "candidate metadata lacks a producer run ID")
        require(isinstance(run_attempt, int) and run_attempt >= 1,
                "candidate metadata lacks a positive producer run attempt")
        if expected_producer_run_id is not None:
            require(run_id == expected_producer_run_id,
                    "replay Flutter run ID does not match published Web metadata")
        if expected_producer_run_attempt is not None:
            require(run_attempt == expected_producer_run_attempt,
                    "replay Flutter run attempt does not match published Web metadata")
        require(metadata.get("flutter_git_sha") == source_sha[:7],
                "candidate short Flutter SHA disagrees with its full producer SHA")
        require(metadata.get("source_branch") == lane, "candidate metadata lane disagrees with the Web lane")

        run, artifacts = producer_attempt(
            api_base, producer_repository, run_id, run_attempt, source_sha, lane, token,
            replay=expected_producer_run_id is not None and expected_producer_run_attempt is not None,
        )
        pair_candidates = [
            artifact for artifact in artifacts
            if artifact.get("name") == f"web-build-pair-reference-attempt{run_attempt}"
            and artifact.get("expired") is False
        ]
        references: list[dict[str, Any]] = []
        for artifact in pair_candidates:
            data = artifact_zip(
                github_url(api_base, f"repos/{producer_repository}/actions/artifacts/{artifact.get('id')}/zip"),
                token,
            )
            reference = read_single_json_artifact(data, "web-build-pair-reference.json")
            if (reference.get("schema") == PAIR_SCHEMA and reference.get("run_id") == run_id
                    and reference.get("run_attempt") == run_attempt and reference.get("source_sha") == source_sha
                    and reference.get("lane") == lane):
                references.append(reference)
        require(len(references) == 1, "exact producer attempt does not have one matching artifact-pair reference")
        reference = references[0]
        expected_artifacts = {
            f"web-build-attempt{run_attempt}": reference.get("bundle_artifact"),
            f"web-build-inventory-attempt{run_attempt}": reference.get("inventory_artifact"),
        }
        selected: dict[str, dict[str, Any]] = {}
        for name, descriptor in expected_artifacts.items():
            require(isinstance(descriptor, dict), f"producer pair reference lacks {name}")
            require(descriptor.get("name") == name,
                    f"producer pair reference names the wrong artifact for {name}")
            artifact_id = str(descriptor.get("id", ""))
            matches = [artifact for artifact in artifacts if str(artifact.get("id")) == artifact_id
                       and artifact.get("name") == name and artifact.get("expired") is False]
            require(len(matches) == 1, f"exact producer artifact {name} is unavailable or mismatched")
            selected[name] = matches[0]

        bundle_name = f"web-build-attempt{run_attempt}"
        inventory_name = f"web-build-inventory-attempt{run_attempt}"
        bundle_archive = artifact_zip(
            github_url(api_base, f"repos/{producer_repository}/actions/artifacts/{selected[bundle_name]['id']}/zip"),
            token,
        )
        inventory_archive = artifact_zip(
            github_url(api_base, f"repos/{producer_repository}/actions/artifacts/{selected[inventory_name]['id']}/zip"),
            token,
        )
        bundle_dir = root / "producer-bundle"
        inventory_dir = root / "producer-inventory"
        unpack_zip(bundle_archive, bundle_dir)
        inventory_files = unpack_zip(inventory_archive, inventory_dir)
        require(len(inventory_files) == 1 and inventory_files[0].name == "web-build.inventory.json",
                "producer inventory artifact does not contain exactly its canonical sidecar")
        inventory_path = inventory_files[0]
        inventory_digest = hashlib.sha256(inventory_path.read_bytes()).hexdigest()
        require(inventory_digest == reference.get("inventory_artifact", {}).get("sha256"),
                "producer inventory bytes do not match the authenticated pair reference")
        if inventory_output is not None:
            inventory_output.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(inventory_path, inventory_output)
        verifier = root / "web_bundle_inventory.py"
        source_verifier(api_base, producer_repository, source_sha, token, verifier)
        comparator = importlib.util.spec_from_file_location("pinned_publish_inventory", verifier)
        require(comparator is not None and comparator.loader is not None,
                "pinned producer comparator cannot be loaded")
        comparator_module = importlib.util.module_from_spec(comparator)
        comparator.loader.exec_module(comparator_module)
        try:
            comparator_module.materialize_public_git_tree(repo_root, candidate_sha, candidate)
        except (OSError, ValueError, subprocess.CalledProcessError) as error:
            raise VerificationError(f"cannot project candidate public Git tree: {error}") from None
        pair = {
            "lane": lane,
            "producer": {
                "repository": producer_repository,
                "run_id": run_id,
                "run_attempt": run_attempt,
                "source_sha": source_sha,
                "bundle_artifact_id": str(selected[bundle_name]["id"]),
                "inventory_artifact_id": str(selected[inventory_name]["id"]),
                "inventory_sha256": inventory_digest,
            },
        }
        run_comparator(verifier, bundle_dir, inventory_path, pair)
        run_comparator(verifier, candidate, inventory_path, pair)

        return {
            "schema": PROOF_SCHEMA,
            "lane": lane,
            "web_repository": os.environ.get("GITHUB_REPOSITORY", ""),
            "web_sha": candidate_sha,
            "producer_repository": producer_repository,
            "producer_run_id": run_id,
            "producer_run_attempt": run_attempt,
            "producer_source_sha": source_sha,
            "bundle_artifact_id": str(selected[bundle_name]["id"]),
            "inventory_artifact_id": str(selected[inventory_name]["id"]),
            "inventory_sha256": inventory_digest,
            "web_workflow_run_id": os.environ.get("GITHUB_RUN_ID", ""),
            "web_workflow_run_attempt": int(os.environ.get("GITHUB_RUN_ATTEMPT", "1")),
            "web_workflow_path": ".github/workflows/web-artifact-inventory.yml",
            "producer_workflow_run_id": str(run.get("id")),
            "producer_workflow_attempt": run_attempt,
        }


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo-root", type=Path, default=Path.cwd())
    parser.add_argument("--candidate-sha", required=True)
    parser.add_argument("--trusted-base-sha")
    parser.add_argument("--lane", choices=("stage", "main"), required=True)
    parser.add_argument("--producer-repository", default="belluga/belluga_now_front")
    parser.add_argument("--proof-output", type=Path)
    parser.add_argument("--inventory-output", type=Path)
    parser.add_argument("--expected-producer-run-id")
    parser.add_argument("--expected-producer-run-attempt", type=int)
    args = parser.parse_args()
    token = os.environ.get("FLUTTER_ACTIONS_READ_TOKEN", "")
    if not token:
        print("ERROR: missing Actions:read credential for the canonical Flutter producer.", file=sys.stderr)
        return 1
    api_base = os.environ.get("GITHUB_API_URL", "https://api.github.com")
    try:
        proof = verify_publish_tree(
            repo_root=args.repo_root.resolve(),
            candidate_sha=args.candidate_sha.lower(),
            base_sha=args.trusted_base_sha.lower() if args.trusted_base_sha else None,
            lane=args.lane,
            producer_repository=args.producer_repository,
            api_base=api_base,
            token=token,
            inventory_output=args.inventory_output,
            expected_producer_run_id=args.expected_producer_run_id,
            expected_producer_run_attempt=args.expected_producer_run_attempt,
        )
        if args.proof_output:
            args.proof_output.parent.mkdir(parents=True, exist_ok=True)
            args.proof_output.write_text(json.dumps(proof, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        print(json.dumps(proof, sort_keys=True))
        return 0
    except (OSError, subprocess.CalledProcessError, VerificationError, ValueError) as error:
        print(f"ERROR: Web artifact provenance verification failed: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""One approved task, end to end: intake gate -> ACK -> patch review -> isolated check -> draft PR.

This module adds no new control. It calls the existing ones in order and refuses to continue
when two of them disagree about which task, scope, base commit or artifact they are handling:

    tools/handoff/bridge.py            Bridge.gate       human approval of the exact scope
    tools/handoff/review_pipeline.py   stage_review      receipt, patch gate, apply --check, replay ledger
    tools/orchestration/stage_patch.py stage             disposable snapshot, review bundle
    tools/orchestration/isolated_tests run_isolated      fixed check in a throwaway tree
    tools/orchestration/draft_publisher publish          draft pull request only

Status vocabulary (owner decision 2026-12-01): QUEUED -> ACK -> EXECUTED -> VERIFIED.
This module never writes VERIFIED: that belongs to the independent reviewer. It never merges,
deploys, starts Claude, calls a paid API or writes to Notion.

The caller must obtain `gate_result`, `receipt` and `expected_record` from separately
authenticated sources, exactly as the modules above require. Passing artifact text as
"expected" defeats every check here.
"""
import hashlib
import json
from pathlib import Path
import sys

# The existing modules import each other in two styles (flat inside tools/handoff, and
# tools.handoff.* from the repository root). Make both resolvable wherever this is run from.
_HERE = Path(__file__).resolve()
for _entry in (str(_HERE.parents[2]), str(_HERE.parent), str(_HERE.parents[1] / "handoff")):
    if _entry not in sys.path:
        sys.path.insert(0, _entry)

from bridge import digest as scope_digest              # noqa: E402
from review_pipeline import stage_review               # noqa: E402
from draft_publisher import publish                    # noqa: E402
from isolated_tests import TestsBlocked, run_isolated  # noqa: E402
from stage_patch import stage                          # noqa: E402


class PipelineBlocked(ValueError):
    """A fixed reason code."""


def _event(record, state, now, **detail):
    record["status"] = state
    record["events"].append({"state": state, "at": now.isoformat(), **detail})


def run_task(*, gate_result, receipt, expected_record, patch_bytes, now, ledger_path,
             checkout_path, work_dir, github_api, repo, test_profile="compile", test_start=None,
             isolation_probe=None):
    """Returns the evidence record and also writes it to <work_dir>/evidence-<key>.json.

    `gate_result` is the (issue_number, task_payload) pair returned by Bridge.gate for the
    owner's approval comment. A task that never passed the gate has no gate_result.
    """
    try:
        issue_number, task = gate_result
        scope = scope_digest(task)
    except (TypeError, ValueError, KeyError):
        raise PipelineBlocked("invalid_gate_result") from None
    # The artifact must belong to the task and issue the owner approved, at this exact scope.
    if not isinstance(receipt, dict) or not isinstance(expected_record, dict):
        raise PipelineBlocked("invalid_metadata")
    if receipt.get("task_digest") != scope or expected_record.get("task_digest") != scope:
        raise PipelineBlocked("artifact_scope_differs_from_approved_scope")
    if receipt.get("issue_number") != issue_number or expected_record.get("issue_number") != issue_number:
        raise PipelineBlocked("artifact_issue_differs_from_approved_issue")
    if receipt.get("repo") != repo or getattr(github_api, "repo", None) != repo:
        raise PipelineBlocked("repository_mismatch")
    base_sha = expected_record.get("checkout_sha")
    work = Path(work_dir).resolve(strict=True)
    checkout = Path(checkout_path).resolve(strict=True)
    if work == checkout or checkout in work.parents:
        raise PipelineBlocked("work_dir_must_be_outside_checkout")

    record = {"schema": 1, "task": task.get("task"), "issue_number": issue_number,
              "approved_scope_sha256": scope, "repo": repo, "base_sha": base_sha,
              "status": "QUEUED", "events": [],
              "verified": False, "merge_authorized": False, "deploy_authorized": False}
    _event(record, "ACK", now, run_id=receipt.get("run_id"), artifact_id=receipt.get("artifact_id"))

    # Receipt and provenance, patch structure, apply --check, then an atomic one-time reservation.
    # A second run for the same task or artifact stops here (ReplayBlocked).
    reserved = stage_review(receipt=receipt, expected_record=expected_record, patch_bytes=patch_bytes,
                            now=now, ledger_path=ledger_path, checkout_path=checkout)
    artifact_sha = reserved["sha256"]
    record["artifact_sha256"] = artifact_sha
    _event(record, "RESERVED", now, paths=reserved["paths"])

    key = hashlib.sha256((base_sha + ":" + artifact_sha + ":" + scope).encode()).hexdigest()
    bundle_path = work / f"bundle-{key[:24]}.json"
    staged = stage(checkout, patch_bytes, artifact_sha, base_sha, scope, bundle_output=bundle_path)
    if staged["idempotency_key"] != key or sorted(staged["paths"]) != sorted(reserved["paths"]):
        raise PipelineBlocked("stage_disagrees_with_review")
    bundle_raw = bundle_path.read_bytes()
    record["bundle_sha256"] = staged["bundle_sha256"]
    record["result_sha256"] = staged["result_sha256"]
    _event(record, "STAGED", now, idempotency_key=key)

    probe = {} if isolation_probe is None else {"isolation_probe": isolation_probe}
    try:
        tests = run_isolated(repo=checkout, base_sha=base_sha, bundle_raw=bundle_raw,
                             bundle_sha=staged["bundle_sha256"], scope_sha=scope, artifact_sha=artifact_sha,
                             profile=test_profile, test_start=test_start, **probe)
    except TestsBlocked as exc:
        tests = {"profile": test_profile, "status": "BLOCKED", "reason": str(exc)}
    record["tests"] = tests
    if tests["status"] not in ("PASSED", "NOT_APPLICABLE"):
        # Nothing is published. The reservation stays: a new task revision is needed.
        _event(record, "BLOCKED", now, reason="tests_" + tests["status"].lower())
        _write(work, key, record)
        return record
    _event(record, "TESTED", now, profile=tests["profile"], result=tests["status"])

    draft = publish(github_api, repo=repo, base_sha=base_sha, bundle_raw=bundle_raw,
                    bundle_hash=staged["bundle_sha256"], scope_sha=scope, artifact_sha=artifact_sha)
    record["draft"] = draft
    _event(record, "EXECUTED", now, draft_status=draft["status"], branch=draft["branch"])
    record["next"] = "independent_review"            # VERIFIED is set by the reviewer, never here
    _write(work, key, record)
    return record


def _write(work, key, record):
    payload = json.dumps(record, sort_keys=True, indent=2).encode()
    with (work / f"evidence-{key[:24]}.json").open("xb") as stream:
        stream.write(payload)

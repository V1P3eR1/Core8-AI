"""Synthetic end-to-end run of the existing handoff controls, with no network and no secrets.

intake (mock Notion + mock GitHub) -> owner approval gate -> ACK -> receipt / patch gate /
apply --check / replay reservation -> disposable staging -> isolated check -> draft PR (fake
GitHub writer) -> evidence awaiting independent review.

Everything external is a test double. This proves the stages agree with each other; it is not
proof of a live run.
"""
import contextlib
import hashlib
import io
import json
import os
from datetime import datetime, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest

import pipeline                                    # also puts tools/handoff on the path
from pipeline import PipelineBlocked, run_task
from bridge import Bridge, Stop, digest, payload
from isolated_tests import TestsBlocked, network_isolation_available, run_isolated
from replay_ledger import ReplayBlocked
from test_bridge import Fake, SOURCE
from test_draft_publisher import FakeApi

REPO = "V1P3eR1/Core8-AI"
OWNER_ID = "123"
NOW = datetime(2026, 12, 1, 22, 0, tzinfo=timezone.utc)
ISOLATION = network_isolation_available()


def git(folder, *args):
    return subprocess.check_output(
        ["git", "-C", str(folder), "-c", "user.name=Test", "-c", "user.email=test@invalid.local", *args])


class EndToEnd(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        root = Path(self.tmp.name)
        self.checkout, self.work, self.scratch = root / "checkout", root / "work", root / "scratch"
        self.checkout.mkdir()
        self.work.mkdir()
        git(self.checkout, "init", "-q")
        (self.checkout / "docs").mkdir()
        (self.checkout / "docs" / "old.md").write_text("original\n")
        (self.checkout / "apps" / "demo").mkdir(parents=True)
        (self.checkout / "apps" / "demo" / "README.md").write_text("demo\n")
        git(self.checkout, "add", "--all")
        git(self.checkout, "commit", "-qm", "fixture")
        self.base = git(self.checkout, "rev-parse", "HEAD").decode().strip()
        self.ledger = root / "replay.db"
        # Intake: one approved Notion task becomes exactly one issue, and stays one on replay.
        self.services = Fake()
        self.bridge = Bridge(self.services, self.services, SOURCE, apply=True)
        with contextlib.redirect_stdout(io.StringIO()):
            self.bridge.sync()
            self.bridge.sync()
        self.assertEqual(len(self.services.issues), 1)
        self.scope = digest(payload(self.services.page))
        self.api = FakeApi(main_sha=self.base)
        self.api.repo = REPO

    # -- helpers ---------------------------------------------------------------------------

    def approval_event(self, user_id=int(OWNER_ID)):
        self.services.approval = {
            "id": 55, "user": {"id": user_id, "type": "User"}, "body": "/core8-implement " + self.scope,
            "created_at": "2026-12-01T20:00:00Z", "updated_at": "2026-12-01T20:00:00Z"}
        return {"action": "created", "issue": {"number": 1}, "comment": dict(self.services.approval)}

    def patch_for(self, files):
        """A real `git diff` of the given files against the fixture, as Claude's patch would be."""
        git(self.checkout.parent, "clone", "-q", str(self.checkout), str(self.scratch))
        for name, text in files.items():
            target = self.scratch / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(text)
        git(self.scratch, "add", "--all")
        return git(self.scratch, "diff", "--cached")

    def metadata(self, patch, issue_number=1, scope=None):
        receipt = {
            "repo": REPO, "run_id": 9001, "artifact_id": 9002, "head_sha": self.base,
            "task_digest": scope or self.scope, "task_revision": 1, "issue_number": issue_number,
            "approver_id": int(OWNER_ID), "run_event": "issue_comment", "run_conclusion": "success",
            "artifact_name": "core8-implementation-patch", "expired": False,
            "artifact_sha256": hashlib.sha256(patch).hexdigest(),
            "created_at": "2026-12-01T21:00:00Z", "expires_at": "2026-12-08T21:00:00Z"}
        expected = dict(receipt, decision="Approved", public_export=True,
                        execution_authorized=True, checkout_sha=self.base)
        return receipt, expected

    def run_it(self, patch, gate, receipt=None, expected=None, **options):
        made_receipt, made_expected = self.metadata(patch)
        return run_task(gate_result=gate, receipt=receipt or made_receipt, expected_record=expected or made_expected,
                        patch_bytes=patch, now=NOW, ledger_path=self.ledger, checkout_path=self.checkout,
                        work_dir=self.work, github_api=self.api, repo=REPO, **options)

    def writes(self):
        return [call for call in self.api.calls if call[0] != "GET"]

    def source_is_untouched(self):
        self.assertEqual(git(self.checkout, "status", "--porcelain", "--untracked-files=all", "--ignored"), b"")
        self.assertEqual(git(self.checkout, "rev-parse", "HEAD").decode().strip(), self.base)

    # -- the approved path -----------------------------------------------------------------

    def test_approved_task_reaches_a_draft_and_waits_for_independent_review(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        patch = self.patch_for({"docs/handoff-note.md": "A harmless note.\n",
                                "apps/demo/hello.py": "def hello():\n    return 'hello'\n"})
        record = self.run_it(patch, gate)
        self.assertEqual([e["state"] for e in record["events"]], ["ACK", "RESERVED", "STAGED", "TESTED", "EXECUTED"])
        self.assertEqual(record["status"], "EXECUTED")
        self.assertEqual(record["draft"]["status"], "CREATED_DRAFT")
        self.assertEqual(record["next"], "independent_review")
        self.assertIs(record["verified"], False)
        self.assertIs(record["merge_authorized"], False)
        self.assertEqual(record["approved_scope_sha256"], self.scope)
        self.assertEqual(record["tests"]["status"], "PASSED")
        self.assertIs(record["tests"]["executed_generated_code"], False)
        pulls = [c for c in self.writes() if c[1] == "pulls"]
        self.assertEqual(len(pulls), 1)
        self.assertIs(pulls[0][2]["draft"], True)
        self.assertFalse(any("merge" in c[1] for c in self.api.calls))
        saved = [p for p in self.work.iterdir() if p.name.startswith("evidence-")]
        self.assertEqual(len(saved), 1)
        self.assertEqual(json.loads(saved[0].read_text()), json.loads(json.dumps(record)))
        self.source_is_untouched()

    def test_documentation_only_change_has_nothing_to_compile_and_still_publishes(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        record = self.run_it(self.patch_for({"docs/handoff-note.md": "A harmless note.\n"}), gate)
        self.assertEqual(record["tests"]["status"], "NOT_APPLICABLE")
        self.assertEqual(record["status"], "EXECUTED")

    def test_the_same_artifact_cannot_run_twice(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        patch = self.patch_for({"docs/handoff-note.md": "A harmless note.\n"})
        self.run_it(patch, gate)
        published = len(self.writes())
        with self.assertRaises(ReplayBlocked):
            self.run_it(patch, gate)
        self.assertEqual(len(self.writes()), published)

    # -- refusals --------------------------------------------------------------------------

    def test_no_owner_approval_means_no_run(self):
        with self.assertRaisesRegex(Stop, "unauthorized_approval"):
            self.bridge.gate(self.approval_event(user_id=456), OWNER_ID)
        patch = self.patch_for({"docs/handoff-note.md": "A harmless note.\n"})
        with self.assertRaisesRegex(PipelineBlocked, "invalid_gate_result"):
            self.run_it(patch, None)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.api.calls, [])

    def test_artifact_for_another_scope_or_issue_is_refused_before_anything_is_reserved(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        patch = self.patch_for({"docs/handoff-note.md": "A harmless note.\n"})
        for kind, changed in (("scope", self.metadata(patch, scope="f" * 64)), ("issue", self.metadata(patch, issue_number=2))):
            with self.assertRaisesRegex(PipelineBlocked, f"artifact_{kind}_differs"):
                self.run_it(patch, gate, receipt=changed[0], expected=changed[1])
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.api.calls, [])

    def test_patch_outside_apps_and_docs_is_refused_and_not_reserved(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        patch = self.patch_for({".github/workflows/evil.yml": "on: push\n"})
        with self.assertRaises(ValueError):
            self.run_it(patch, gate)
        self.assertFalse(self.ledger.exists())
        self.assertEqual(self.api.calls, [])
        self.source_is_untouched()

    def test_change_that_does_not_compile_is_blocked_and_nothing_is_published(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        record = self.run_it(self.patch_for({"apps/demo/broken.py": "def broken(:\n"}), gate)
        self.assertEqual(record["status"], "BLOCKED")
        self.assertEqual(record["tests"]["status"], "FAILED")
        self.assertNotIn("draft", record)
        self.assertEqual(self.writes(), [])
        self.assertNotIn(str(self.tmp.name), json.dumps(record))

    def test_code_is_never_executed_when_the_network_cannot_be_cut(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        marker = Path(self.tmp.name) / "executed"
        patch = self.patch_for({"apps/demo/test_marker.py": f"open({str(marker)!r}, 'w').close()\n"})
        record = self.run_it(patch, gate, test_profile="unittest", test_start="apps/demo",
                             isolation_probe=lambda: False)
        self.assertEqual(record["status"], "BLOCKED")
        self.assertEqual(record["tests"], {"profile": "unittest", "status": "BLOCKED",
                                           "reason": "network_isolation_unavailable"})
        self.assertFalse(marker.exists())
        self.assertEqual(self.writes(), [])

    def test_test_folder_is_chosen_by_the_caller_and_must_be_inside_apps(self):
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        record = self.run_it(self.patch_for({"docs/handoff-note.md": "x\n"}), gate,
                             test_profile="unittest", test_start="../../etc")
        self.assertEqual(record["tests"]["reason"], "invalid_test_start")
        with self.assertRaisesRegex(TestsBlocked, "unknown_profile"):
            run_isolated(repo=self.checkout, base_sha=self.base, bundle_raw=b"{}", bundle_sha="0" * 64,
                         scope_sha=self.scope, artifact_sha="0" * 64, profile="bash -c anything")

    # -- executing generated tests, only with the network cut -------------------------------

    GENERATED = {
        "apps/demo/calc.py": "def add(a, b):\n    return a + b\n",
        "apps/demo/test_calc.py": (
            "import os\nimport socket\nimport unittest\nfrom calc import add\n\n\n"
            "class CalcTests(unittest.TestCase):\n"
            "    def test_add(self):\n        self.assertEqual(add(2, 3), 5)\n\n"
            "    def test_no_caller_secrets_are_visible(self):\n"
            "        self.assertNotIn('CORE8_FAKE_SECRET', os.environ)\n"
            "        self.assertNotIn('GITHUB_TOKEN', os.environ)\n\n"
            "    def test_there_is_no_network(self):\n"
            "        self.assertEqual([name for _, name in socket.if_nameindex()], ['lo'])\n"
            "        with self.assertRaises(OSError):\n"
            "            socket.create_connection(('1.1.1.1', 443), timeout=2)\n"),
    }

    @unittest.skipUnless(ISOLATION, "this host cannot create an empty network namespace")
    def test_generated_tests_run_without_network_or_secrets_then_publish(self):
        os.environ["CORE8_FAKE_SECRET"] = "must-not-reach-the-child"
        os.environ["GITHUB_TOKEN"] = "must-not-reach-the-child"
        self.addCleanup(os.environ.pop, "CORE8_FAKE_SECRET", None)
        self.addCleanup(os.environ.pop, "GITHUB_TOKEN", None)
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        record = self.run_it(self.patch_for(self.GENERATED), gate, test_profile="unittest", test_start="apps/demo")
        self.assertEqual(record["tests"]["status"], "PASSED", record["tests"].get("output_tail"))
        self.assertIs(record["tests"]["executed_generated_code"], True)
        self.assertIs(record["tests"]["network_isolated"], True)
        self.assertIn("Ran 3 tests", record["tests"]["output_tail"])
        self.assertEqual(record["status"], "EXECUTED")
        self.assertNotIn("must-not-reach-the-child", json.dumps(record))
        self.source_is_untouched()

    @unittest.skipUnless(ISOLATION, "this host cannot create an empty network namespace")
    def test_failing_generated_test_blocks_publication(self):
        files = dict(self.GENERATED)
        files["apps/demo/calc.py"] = "def add(a, b):\n    return a - b\n"
        gate = self.bridge.gate(self.approval_event(), OWNER_ID)
        record = self.run_it(self.patch_for(files), gate, test_profile="unittest", test_start="apps/demo")
        self.assertEqual(record["status"], "BLOCKED")
        self.assertEqual(record["tests"]["status"], "FAILED")
        self.assertEqual(self.writes(), [])


if __name__ == "__main__":
    unittest.main()

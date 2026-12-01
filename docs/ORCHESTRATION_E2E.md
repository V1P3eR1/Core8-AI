# Handoff pipeline: one task end to end (synthetic)

Status: **implemented and tested offline with test doubles. Not activated. No live run.**
Nothing here starts Claude, calls a paid API, writes to Notion, merges or deploys.

## What was missing

The controls existed on separate draft branches and had never been run together:

| Stage | Existing code | Source |
|---|---|---|
| Intake, one issue per task, owner approval of the exact scope | `tools/handoff/bridge.py` | main (PR #15) |
| Receipt and provenance, patch gate, `git apply --check`, one-time reservation | `tools/handoff/review_pipeline.py` and its modules | draft PR #73 |
| Disposable snapshot and review bundle | `tools/orchestration/stage_patch.py` | draft PR #74 |
| Draft pull request only | `tools/orchestration/draft_publisher.py` | draft PR #74 |

This branch merges the #73 and #74 branches unchanged and adds two things:

- `tools/orchestration/pipeline.py` — calls the stages above in order for one task and stops
  if they disagree about the task, issue, scope hash, base commit or artifact. It adds no new
  approval path and no new store.
- `tools/orchestration/isolated_tests.py` — the stage that did not exist: a fixed check on the
  staged result in a throwaway tree, before anything is published.

## Flow and statuses

`QUEUED` (issue exists) → `ACK` (owner approval verified by `Bridge.gate`) → `RESERVED` →
`STAGED` → `TESTED` → `EXECUTED` (draft pull request exists) → independent review.

`VERIFIED` is never written by this code; it belongs to the independent reviewer. A failed or
blocked check ends in `BLOCKED` with nothing published. The reservation is kept in that case,
as in the existing design: a new task revision and a fresh approval are needed.

Each run writes one evidence file, `evidence-<key>.json`, outside the checkout: task, issue,
scope hash, base commit, artifact / bundle / result hashes, check profile and result, draft
branch, and `verified: false`, `merge_authorized: false`.

## The isolated check

| Profile | Runs generated code | Condition |
|---|---|---|
| `compile` (default) | No — `py_compile` on changed `.py` files | none |
| `unittest` | Yes — `unittest discover` in a folder under `apps/` named by the caller | only inside an empty network namespace; refused if one cannot be created |

In both: tree rebuilt from `git archive` plus the bundle's verified files in a temporary folder;
minimal environment with none of the caller's variables; CPU, memory, file-size and open-file
limits; 120-second timeout; output kept as a hash and a short tail, withheld if it matches a
secret pattern. The profile and test folder come from the trusted caller, never from task text
or the patch.

**Limits.** This is not a security sandbox. Generated code in the `unittest` profile can still
read whatever the runner user can read on that machine and use its CPU and disk within the
limits. Run it only on a runner that holds no credentials. GitHub-hosted Ubuntu runners may not
allow unprivileged network namespaces; there the `unittest` profile is refused and the two tests
that execute code are skipped. Only Python checks exist; there is no Node or frontend profile.

## Run the scenario

```bash
python -m unittest discover -s tools/orchestration -p 'test_pipeline_e2e.py' -v
```

11 tests: the approved path to a draft; documentation-only change; replay refused; no owner
approval; artifact for another scope or issue; patch outside `apps/` and `docs/`; change that
does not compile; code never executed when the network cannot be cut; caller-chosen test
folder; generated tests run with no network and no caller secrets; failing generated test
blocks publication.

## Still required before any live use (owner approvals)

1. Review and merge order for #73, #74 and this branch. Nothing is merged.
2. An authenticated source for `gate_result`, `receipt` and `expected_record` in a workflow.
   Today only tests construct them. No workflow calls `pipeline.run_task`.
3. A durable replay ledger across runners (the PostgreSQL ledger in #73 is tested in CI only;
   this pipeline uses the SQLite ledger).
4. Protected environments, branch protection on main, the restricted credentials and budget
   limits listed in `docs/HANDOFF.md`.
5. One harmless live round trip, recorded with its run link.

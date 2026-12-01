#!/usr/bin/env python3
"""Run a fixed check on an already validated review bundle, in a throwaway folder.

This is NOT a security sandbox. It narrows what generated code can reach:

- the tree is rebuilt from `git archive <base>` plus the bundle's verified files, in a
  temporary folder that is deleted afterwards; the source checkout is never written;
- the command comes from a fixed table chosen by the trusted caller, never from task text,
  the patch or the bundle;
- the child gets a minimal environment (no tokens, no caller variables), CPU, memory, file-size
  and open-file limits, and a wall-clock timeout;
- a profile that EXECUTES generated code runs only inside a new network namespace with no
  interfaces. If that cannot be created, the run is refused; it is never run with network.

Run it only on a host that holds no credentials (a read-only checkout token at most).
"""
import base64
import hashlib
import io
import os
from pathlib import Path
import re
import resource
import shutil
import subprocess
import sys
import tarfile
import tempfile

from draft_publisher import PublishBlocked, inspect_bundle
from stage_patch import StageRejected, git

SECRET = re.compile(rb"(?:sk-ant-|sk-proj-|ghp_|github_pat_|ntn_)[A-Za-z0-9_-]{12,}|-----BEGIN [A-Z ]*PRIVATE KEY-----")
MAX_OUTPUT = 20_000
WALL_SECONDS = 120


class TestsBlocked(ValueError):
    """A fixed reason code. Never carries child output."""


def _compile_command(paths):
    targets = [p for p in paths if p.endswith(".py")]
    # py_compile parses and writes bytecode to a throwaway cache; it does not run the files.
    return [sys.executable, "-I", "-m", "py_compile", *targets] if targets else None


def _unittest_command(paths, start):
    # The start folder is the import root, so tests import the files next to them by name.
    return [sys.executable, "-I", "-m", "unittest", "discover", "-s", start, "-p", "test_*.py"]


# name -> (executes generated code?, command builder)
PROFILES = {
    "compile": (False, _compile_command),
    "unittest": (True, _unittest_command),
}


def network_isolation_available():
    """True if an empty network namespace can be created without privileges on this host."""
    tool = shutil.which("unshare")
    if not tool:
        return False
    try:
        probe = subprocess.run([tool, "--user", "--map-root-user", "--net", "true"],
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                               timeout=10, check=False, env={"PATH": os.defpath})
    except (OSError, subprocess.TimeoutExpired):
        return False
    return probe.returncode == 0


def _limits():
    resource.setrlimit(resource.RLIMIT_CPU, (60, 60))
    resource.setrlimit(resource.RLIMIT_AS, (2 * 1024 ** 3, 2 * 1024 ** 3))
    resource.setrlimit(resource.RLIMIT_FSIZE, (50 * 1024 ** 2, 50 * 1024 ** 2))
    resource.setrlimit(resource.RLIMIT_NOFILE, (256, 256))
    resource.setrlimit(resource.RLIMIT_CORE, (0, 0))
    os.setsid()


def _materialize(repo, base_sha, files, target):
    archive = git(repo, "archive", "--format=tar", base_sha)
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:") as tar:
        for member in tar.getmembers():
            p = Path(member.name)
            if p.is_absolute() or ".." in p.parts or member.issym() or member.islnk() or member.isdev():
                raise TestsBlocked("unsafe_base_archive")
        tar.extractall(path=target, filter="data")
    for path, encoded in files:                      # already path- and hash-checked by inspect_bundle
        destination = target / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        if destination.is_symlink() or not destination.resolve().is_relative_to(target.resolve()):
            raise TestsBlocked("unsafe_destination")
        destination.write_bytes(base64.b64decode(encoded))


def run_isolated(*, repo, base_sha, bundle_raw, bundle_sha, scope_sha, artifact_sha,
                 profile, test_start=None, isolation_probe=network_isolation_available):
    """Returns a small evidence record. Raises TestsBlocked when the check cannot be run safely."""
    if profile not in PROFILES:
        raise TestsBlocked("unknown_profile")
    executes, build = PROFILES[profile]
    try:
        _, files = inspect_bundle(bundle_raw, bundle_sha, base_sha=base_sha,
                                  scope_sha=scope_sha, artifact_sha=artifact_sha)
    except PublishBlocked as exc:
        raise TestsBlocked("bundle_" + str(exc)) from None
    paths = sorted(path for path, _ in files)
    if executes:
        # The folder holding tests is named by the trusted caller and must be inside apps/.
        if (not isinstance(test_start, str) or not re.fullmatch(r"apps(?:/[A-Za-z0-9_][A-Za-z0-9_.-]*)+", test_start)
                or ".." in test_start.split("/")):
            raise TestsBlocked("invalid_test_start")
        command = build(paths, test_start)
    else:
        command = build(paths)
    isolated = False
    if executes:
        if not isolation_probe():
            raise TestsBlocked("network_isolation_unavailable")
        command = [shutil.which("unshare"), "--user", "--map-root-user", "--net", "--", *command]
        isolated = True
    repo = Path(repo).resolve(strict=True)
    with tempfile.TemporaryDirectory(prefix="core8-tests-") as temp:
        work, home = Path(temp) / "tree", Path(temp) / "home"
        work.mkdir()
        home.mkdir()
        try:
            _materialize(repo, base_sha, files, work)
        except StageRejected as exc:
            raise TestsBlocked(str(exc)) from None
        if command is None:
            return {"profile": profile, "status": "NOT_APPLICABLE", "executed_generated_code": False,
                    "network_isolated": False, "paths": paths, "output_sha256": None, "output_tail": ""}
        if executes and not (work / test_start).is_dir():
            raise TestsBlocked("test_start_missing")
        env = {"PATH": os.defpath, "HOME": str(home), "TMPDIR": str(home), "LC_ALL": "C",
               "PYTHONDONTWRITEBYTECODE": "1", "PYTHONNOUSERSITE": "1",
               "PYTHONPYCACHEPREFIX": str(home / "pycache")}
        try:
            done = subprocess.run(command, cwd=work, env=env, stdin=subprocess.DEVNULL,
                                  stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                  timeout=WALL_SECONDS, check=False, preexec_fn=_limits)
        except subprocess.TimeoutExpired:
            return {"profile": profile, "status": "FAILED", "reason": "timeout",
                    "executed_generated_code": executes, "network_isolated": isolated,
                    "paths": paths, "output_sha256": None, "output_tail": ""}
        except OSError:
            raise TestsBlocked("runner_unavailable") from None
        output = done.stdout[-MAX_OUTPUT:]
        tail = "[withheld: possible secret in output]" if SECRET.search(output) else output.decode("utf-8", "replace")
        tail = tail.replace(str(work), "<tree>").replace(str(home), "<home>")
        return {"profile": profile, "status": "PASSED" if done.returncode == 0 else "FAILED",
                "exit_code": done.returncode, "executed_generated_code": executes,
                "network_isolated": isolated, "paths": paths,
                "output_sha256": hashlib.sha256(done.stdout).hexdigest(), "output_tail": tail[-2000:]}

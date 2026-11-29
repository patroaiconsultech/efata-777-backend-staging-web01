"""EFATA-DG03. Local SQL build fixture. No application route or remote repository."""
import hashlib
import os
from pathlib import Path
import sqlite3
import subprocess
from tempfile import TemporaryDirectory

CAPABILITY = "dg03.sql.transition.v1"
TARGET = "examples/dg03_task_transition.sql"
BRANCH = "lab/dg03-r02"
STATES = ("todo", "doing", "done")
ACCEPTANCE = {"todo": "doing", "doing": "done", "done": "done"}


def digest(data):
    return hashlib.sha256(data).hexdigest()


def generate(mapping):
    if set(mapping) != set(STATES) or any(v not in STATES for v in mapping.values()):
        raise ValueError("unsupported task state")
    cases = [f"  WHEN '{state}' THEN '{mapping[state]}'" for state in STATES]
    return ("SELECT CASE ?\n" + "\n".join(cases) + "\n  ELSE NULL END;\n").encode()


def evaluate(source):
    with sqlite3.connect(":memory:") as db:
        db.setlimit(sqlite3.SQLITE_LIMIT_SQL_LENGTH, 512)
        db.set_authorizer(lambda op, *_: sqlite3.SQLITE_OK if op == sqlite3.SQLITE_SELECT
                          else sqlite3.SQLITE_DENY)
        db.set_progress_handler(lambda: 1, 1000)
        cases = {**ACCEPTANCE, "invalid": None}
        return [{"given": key, "expected": value, "actual": db.execute(
            source.decode(), (key,)).fetchone()[0]} for key, value in cases.items()]


def git(root, *args):
    # Only trusted orchestrator constants reach Git. No user-specified refs, flags or hooks.
    env = {"PATH": os.defpath + ":/usr/local/bin", "HOME": "/nonexistent",
           "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": "/dev/null",
           "GIT_TERMINAL_PROMPT": "0", "LC_ALL": "C"}
    return subprocess.run(["git", "-c", "core.hooksPath=/dev/null",
                           "-c", "protocol.allow=never", *args], cwd=root, env=env,
                          check=True, capture_output=True, timeout=15).stdout


def build(snapshot, *, base, tenant, task, approval, queue, lease, mapping):
    """snapshot is a trusted local Git bundle prepared by the lab runner."""
    source = generate(mapping)
    scope = (CAPABILITY, base, tenant, task, digest(source), lease.fence)
    if approval != scope or (lease.tenant, lease.task) != (tenant, task):
        raise PermissionError("approval/lease scope mismatch")
    from orkio_v2.services.capability_policy import CapabilityPolicy
    policy = CapabilityPolicy.from_env().manifest(privileged=False)
    if policy["proposal_only"] is not True or policy["external_write"] is not False:
        raise PermissionError("DG06 proposal-only policy required")
    with TemporaryDirectory(prefix="dg03-") as tmp:
        root = Path(tmp)
        git(root, "init", "-q", "--template=")
        # Read an operator-created local bundle. No remotes are configured.
        git(root, "bundle", "unbundle", str(Path(snapshot).resolve()))
        git(root, "checkout", "-qb", BRANCH, base)
        if git(root, "remote").strip():
            raise RuntimeError("unexpected remote")
        dest = root / TARGET
        if dest.parent.is_symlink():
            raise FileExistsError("unsafe parent")
        dest.parent.mkdir(exist_ok=True)
        with dest.open("xb") as f:
            f.write(source)
        git(root, "add", "-f", "--", TARGET)
        patch = git(root, "diff", "--cached", "--no-ext-diff", "--no-textconv",
                    "--full-index", "--no-renames", "--", TARGET)
        cases = evaluate(dest.read_bytes())
        passed = all(c["actual"] == c["expected"] for c in cases)
        receipt = dict(version=1, tenant_id=tenant, task_id=task, fence=lease.fence,
                       base=base, branch=BRANCH, capability=CAPABILITY, path=TARGET,
                       source_sha256=digest(source), patch_sha256=digest(patch),
                       tests=cases, status="PASS" if passed else "FAIL")
        if not passed:
            queue.fail(lease)
            return receipt, None
        result = queue.complete_step(lease, 1, 1, True)
        if result != "committed":
            raise PermissionError("receipt withheld: " + result)
        return receipt, patch
